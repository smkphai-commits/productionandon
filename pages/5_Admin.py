from datetime import time as dtime, date as ddate, datetime as ddatetime, timedelta

import pandas as pd
import pymysql
import streamlit as st
import base64
import re

import auth
import branding
import crypto_utils
import db
import mail
import metrics
import plc_service
import sched
from plc import PLCClient, PLCError

branding.apply()
auth.require_role("admin")
auth.sidebar_user_box()
user = auth.current_user()
admin_locked_area_id = auth.scoped_area_id()
all_config_areas = db.list_areas()
visible_config_areas = [a for a in all_config_areas if not admin_locked_area_id or a["id"] == admin_locked_area_id]

st.title("⚙️ Admin")
if admin_locked_area_id:
    locked_name = next((a["name"] for a in visible_config_areas), None)
    st.info(f"Area-limited Admin: **{locked_name or 'Assigned Area'}**. Configuration screens are restricted to this Area.")

tab_areas, tab_lines, tab_machines, tab_models, tab_defects, tab_plc_test, tab_users, tab_mail, tab_access_control, tab_mtbf, tab_downtime_maintenance = st.tabs(
    ["Areas", "Lines", "🛠️ Machines", "Models", "🔍 Defect Codes", "🧪 PLC Test", "Users", "📧 Mail Alerts", "🔐 Access Control", "📊 MTBF & MTTR", "🗑️ Downtime Records"]
)

# ---------------------------------------------------------------------------
# Areas
# ---------------------------------------------------------------------------
with tab_areas:
    st.subheader("Areas")
    st.caption("Every Line belongs to an Area, and every Operator/Leader "
               "account is scoped to one Area.")

    areas = visible_config_areas
    if areas:
        st.dataframe(pd.DataFrame([{"ID": a["id"], "Name": a["name"]} for a in areas]),
                     width='stretch', hide_index=True)

    if not admin_locked_area_id:
        st.markdown("#### Add an area")
        with st.form("add_area", clear_on_submit=True):
            area_name = st.text_input("Area name", placeholder="e.g. Assembly, Packing, Line 1 Bldg")
            if st.form_submit_button("Add area"):
                if area_name.strip():
                    try:
                        db.create_area(area_name.strip())
                        st.success(f"Area '{area_name}' added.")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Could not add area: {e}")
                else:
                    st.error("Area name is required.")

    if not admin_locked_area_id:
        st.markdown("#### Rename / delete an area")
        if areas:
            edit_area = st.selectbox("Area to edit", areas, format_func=lambda a: a["name"],
                                      key="edit_area_select")
            with st.form("edit_area_form"):
                new_area_name = st.text_input("Name", value=edit_area["name"])
                csave, cdel = st.columns(2)
                if csave.form_submit_button("Save changes"):
                    db.rename_area(edit_area["id"], new_area_name.strip())
                    st.success("Area renamed.")
                    st.rerun()
                if cdel.form_submit_button("🗑️ Delete area", type="secondary"):
                    db.delete_area(edit_area["id"])
                    st.success("Area deleted (and its Lines with it).")
                    st.rerun()

# ---------------------------------------------------------------------------
# Lines
# ---------------------------------------------------------------------------
with tab_lines:
    st.subheader("Lines")
    st.caption("Each line has its own counting method and, when PLC is selected, its own dedicated PLC connection + DM count register + MR reset register. There is no global PLC register fallback. Keep daily Andon / downtime availability enabled for lines that should be selectable as running today. Production Planning / Line Board and OEE can be disabled independently.")

    areas = visible_config_areas
    if not areas:
        st.info("No Area is assigned to this Admin account.")
        st.stop()

    lines_area = st.selectbox("Area", areas, format_func=lambda a: a["name"], key="lines_area_select")
    lines = db.list_lines(area_id=lines_area["id"])

    if lines:
        df = pd.DataFrame([{
            "ID": l["id"], "Name": l["name"],
            "Counting": "📡 PLC DM" if l["counting_source"] == "plc" else ("👆 Manual + PLC DM" if l["counting_source"] == "both" else "👆 Manual"),
            "PLC": f"{l.get('plc_host') or '—'}:{l.get('plc_port') or 8501}" if l["counting_source"] in ("plc","both") else "—",
            "DM count": f"DM{l.get('plc_dm_count')}" if l.get('plc_dm_count') is not None else "—",
            "MR reset": f"MR{l.get('plc_mr_reset')}" if l.get('plc_mr_reset') is not None else "—",
            "Planning / Line Board": "Yes" if bool(l.get("planning_enabled", 1)) else "No",
            "OEE": "Yes" if bool(l.get("oee_enabled")) else "No",
            "1st Board + 1st 5": "Yes" if bool(l.get("first_board_5_required")) else "No",
            "Available for daily Andon / downtime": "Yes" if bool(l["active"]) else "No",
        } for l in lines])
        st.dataframe(df, width='stretch', hide_index=True)

    st.markdown(f"#### Add a line to {lines_area['name']}")
    with st.form("add_line", clear_on_submit=True):
        name = st.text_input("Line name")
        add_planning = st.checkbox("Enable Production Planning / Line Board monitoring", value=True, key="add_line_planning", help="Turn this off for lines used only for Andon and downtime reporting. The line remains available on Downtime Report and Andon pages.")
        add_oee = st.radio("Enable OEE for this line?", ["No", "Yes"], horizontal=True, key="add_line_oee")
        add_first_board_5 = st.radio("Require 1st Board and 1st 5 confirmation for every production plan?", ["No", "Yes"], horizontal=True, key="add_line_first_board_5")
        st.caption("When enabled, every production plan requires a 1st Board and 1st 5 confirmation before Start production. The same gate is shown for the first planned process and after each changeover. During the gate, counting is active but production target accumulation is paused.")

        st.markdown("##### Count input")
        add_source = st.radio("How should production be counted?", ["manual", "plc", "both"],
                              format_func=lambda x: {"manual":"👆 Manual screen count", "plc":"📡 PLC DM automatic count", "both":"👆 Manual + 📡 PLC DM"}[x],
                              horizontal=True, key="add_line_source")
        ap1, ap2 = st.columns(2)
        add_plc_host = ap1.text_input("PLC IP address", placeholder="e.g. 192.168.0.11", disabled=(add_source == "manual"))
        add_plc_port = ap2.number_input("PLC port", min_value=1, value=8501, disabled=(add_source == "manual"))
        ap3, ap4 = st.columns(2)
        add_dm = ap3.number_input("Dedicated DM — Count", min_value=0, value=100, step=1, disabled=(add_source == "manual"), help="This DM is the automatic production counter. Each increase is converted using the running model's PCS/count setting.")
        add_mr = ap4.number_input("Dedicated MR — Reset", min_value=0, value=0, step=1, disabled=(add_source == "manual"), help="This MR is pulsed ON then OFF when an Admin/Leader resets the production count.")

        if st.form_submit_button("Add line"):
            if name.strip():
                try:
                    if add_source != "manual" and not add_plc_host.strip():
                        st.error("PLC counting needs a PLC IP address.")
                    else:
                        db.create_line(lines_area["id"], name.strip(), dtime(0, 0), 60, 1440, "piece", 1)
                        created = next((x for x in db.list_lines(area_id=lines_area["id"]) if x["name"] == name.strip()), None)
                        if created:
                            db.update_line(created["id"], oee_enabled=(add_oee == "Yes"),
                                           planning_enabled=add_planning,
                                           first_board_5_required=(add_first_board_5 == "Yes"))
                            db.update_line_plc_config(created["id"], counting_source=add_source,
                                                      plc_host=add_plc_host.strip() or None, plc_port=int(add_plc_port),
                                                      plc_dm_count=int(add_dm) if add_source != "manual" else None,
                                                      plc_mr_reset=int(add_mr) if add_source != "manual" else None)
                        st.success(f"Line '{name}' added to {lines_area['name']}.")
                        st.rerun()
                except Exception as e:
                    st.error(f"Could not add line: {e}")
            else:
                st.error("Line name is required.")

    st.markdown("#### Edit line availability / settings")
    if lines:
        edit_line = st.selectbox("Line to edit", lines, format_func=lambda l: l["name"], key="edit_line_select")
        with st.form("edit_line_form"):
            new_name = st.text_input("Name", value=edit_line["name"])
            new_planning_enabled = st.checkbox(
                "Enable Production Planning / Line Board monitoring",
                value=bool(edit_line.get("planning_enabled", 1)),
                help="Uncheck for a downtime-only line. It will remain available for Andon, Technician activity, Downtime Report and downtime email tables, but will not appear in production planning or OEE views."
            )
            new_oee = st.radio("Enable OEE for this line?", ["No", "Yes"], index=1 if bool(edit_line.get("oee_enabled")) else 0, horizontal=True, key=f"edit_line_oee_{edit_line['id']}")
            new_first_board_5 = st.radio("Require 1st Board and 1st 5 confirmation for every production plan?", ["No", "Yes"], index=1 if bool(edit_line.get("first_board_5_required")) else 0, horizontal=True, key=f"edit_line_first_board_5_{edit_line['id']}")
            st.caption("When enabled, every production plan requires 1st Board and 1st 5 confirmation before production can start, including the first plan of the shift and every plan after changeover. During the gate, the product counter is active but production target accumulation is paused.")
            new_active = st.checkbox(
                "Available for daily running-line activation (Andon / downtime)",
                value=bool(edit_line["active"]),
                help=(
                    "Keep this checked when the line must be selectable as running today for "
                    "Andon / downtime monitoring. This is independent from Production Planning / Line Board. "
                    "For a downtime-only line: keep this checked, turn Production Planning off, and set OEE to No."
                ),
            )
            st.caption(
                "Downtime-only setup: availability ON + Production Planning OFF + OEE No. "
                "Then select the line under Leader Setup → Lines running today."
            )

            st.markdown("##### Count input")
            source_options = ["manual", "plc", "both"]
            current_source = edit_line.get("counting_source") or "manual"
            new_source = st.radio("How this line's count is captured", source_options,
                                  index=source_options.index(current_source) if current_source in source_options else 0,
                                  format_func=lambda x: {"manual":"👆 Manual screen count", "plc":"📡 PLC DM automatic count", "both":"👆 Manual + 📡 PLC DM"}[x],
                                  horizontal=True)
            pc1, pc2 = st.columns(2)
            new_plc_host = pc1.text_input("PLC IP address", value=edit_line.get("plc_host") or "", disabled=(new_source == "manual"))
            new_plc_port = pc2.number_input("PLC port", min_value=1, value=int(edit_line.get("plc_port") or 8501), disabled=(new_source == "manual"))
            pr1, pr2 = st.columns(2)
            new_dm = pr1.number_input("Dedicated DM — Count", min_value=0, value=int(edit_line.get("plc_dm_count") if edit_line.get("plc_dm_count") is not None else 100), step=1, disabled=(new_source == "manual"))
            new_mr = pr2.number_input("Dedicated MR — Reset", min_value=0, value=int(edit_line.get("plc_mr_reset") if edit_line.get("plc_mr_reset") is not None else 0), step=1, disabled=(new_source == "manual"))
            st.caption("DM is read automatically by the background PLC poller. MR is only pulsed for a deliberate reset. These addresses belong to this line and never fall back to a global setting.")

            csave, cdel = st.columns(2)
            if csave.form_submit_button("Save changes"):
                if new_source in ("plc", "both") and not new_plc_host.strip():
                    st.error("PLC counting needs a PLC IP address.")
                else:
                    blocking_plans = []
                    if not new_planning_enabled:
                        current_shift_start = db.production_shift_start()
                        current_shift_plans = db.list_plans_for_shift(
                            edit_line["id"], shift_start=current_shift_start,
                            include_cancelled=False,
                        )
                        blocking_plans = [
                            plan for plan in current_shift_plans
                            if (plan.get("status") or "").lower() in ("active", "pending")
                        ]
                    if blocking_plans:
                        plan_labels = ", ".join(
                            f"#{plan.get('seq')} {plan.get('model_name') or ''}".strip()
                            for plan in blocking_plans
                        )
                        st.error(
                            "Cannot disable Production Planning while this line has an active or pending "
                            f"plan in the current shift ({plan_labels}). Complete the active plan or remove "
                            "pending plans first, then save the downtime-only setting."
                        )
                    else:
                        db.update_line(edit_line["id"], name=new_name.strip(), shift_start_time=dtime(0, 0),
                                        window_minutes=60, shift_length_minutes=1440, active=new_active,
                                        oee_enabled=(new_oee == "Yes"),
                                        planning_enabled=new_planning_enabled,
                                        first_board_5_required=(new_first_board_5 == "Yes"))
                        db.update_line_plc_config(edit_line["id"], counting_source=new_source,
                                                  plc_host=new_plc_host.strip() or None, plc_port=int(new_plc_port),
                                                  plc_dm_count=int(new_dm) if new_source != "manual" else None,
                                                  plc_mr_reset=int(new_mr) if new_source != "manual" else None)
                        st.success("Line updated.")
                        st.rerun()
            if cdel.form_submit_button("🗑️ Delete line", type="secondary"):
                db.delete_line(edit_line["id"])
                st.success("Line deleted.")
                st.rerun()

# ---------------------------------------------------------------------------
# Machines (Andon)
# ---------------------------------------------------------------------------
with tab_machines:
    st.subheader("🛠️ Machines")
    st.caption("Machines are attached to Lines and are the equipment monitored by the Andon workflow.")
    areas = visible_config_areas
    if not areas:
        st.info("No Area is assigned to this Admin account.")
    else:
        area_for_m = st.selectbox("Area", areas, format_func=lambda a: a["name"], key="machine_area")
        lines_for_m = db.list_lines(area_id=area_for_m["id"])
        if not lines_for_m:
            st.info("Add a Line to this Area first.")
        else:
            line_for_m = st.selectbox("Line", lines_for_m, format_func=lambda l: l["name"], key="machine_line")
            machines = db.list_machines(line_id=line_for_m["id"])
            if machines:
                st.dataframe(pd.DataFrame([{"ID": m["id"], "Machine": m["name"]} for m in machines]),
                             width="stretch", hide_index=True)

            with st.form("add_machine", clear_on_submit=True):
                machine_name = st.text_input("Machine name", placeholder="e.g. Press 01")
                if st.form_submit_button("Add machine"):
                    if machine_name.strip():
                        try:
                            db.create_machine(line_for_m["id"], machine_name.strip())
                            st.success(f"Machine '{machine_name}' added.")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Could not add machine: {e}")
                    else:
                        st.error("Machine name is required.")

            if machines:
                edit_machine = st.selectbox("Machine to edit", machines,
                                            format_func=lambda m: m["name"],
                                            key="edit_machine_select")
                with st.form("edit_machine_form"):
                    new_machine_name = st.text_input("Name", value=edit_machine["name"])
                    csave, cdel = st.columns(2)
                    if csave.form_submit_button("Save changes"):
                        if new_machine_name.strip():
                            db.update_machine(edit_machine["id"], new_machine_name.strip())
                            st.success("Machine updated.")
                            st.rerun()
                        else:
                            st.error("Machine name is required.")
                    if cdel.form_submit_button("🗑️ Delete machine", type="secondary"):
                        try:
                            db.delete_machine(edit_machine["id"])
                            st.success("Machine deleted.")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Could not delete machine: {e}")

# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
with tab_models:
    st.subheader("Models")
    st.caption("Count conversion belongs to the model. When that model is running, its PCS/count rule is used automatically by both manual counting and PLC DM counting.")

    all_lines = db.list_lines(area_id=admin_locked_area_id) if admin_locked_area_id else db.list_lines()
    models = db.list_models_for_area(admin_locked_area_id) if admin_locked_area_id else db.list_models()
    if models:
        visible_area_ids = {int(admin_locked_area_id)} if admin_locked_area_id else None
        model_lines_map = {
            m["id"]: [l for l in db.list_lines_for_model(m["id"]) if visible_area_ids is None or l["area_id"] in visible_area_ids]
            for m in models
        }
        st.dataframe(pd.DataFrame([{
            "ID": m["id"], "Name": m["name"],
            "Base Model / Defect Summary Group": (m.get("mother_model_name") or "").strip() or f"(Actual: {m['name']})",
            "Ideal cycle (s/pc)": float(m["ideal_cycle_time_seconds"]),
            "Count unit": m.get("count_unit") or "piece",
            "PCS / count": int(m.get("pieces_per_count") or 1),
            "Solder paste thawing": "Yes" if bool(m.get("solder_paste_thawing_required")) else "No",
            "Allowed lines": ", ".join(f"{l['area_name']}/{l['name']}" for l in model_lines_map[m["id"]]) or "— none —",
        } for m in models]), width='stretch', hide_index=True)

    st.markdown("#### Add a model")
    with st.form("add_model", clear_on_submit=True):
        c1, c2 = st.columns(2)
        mname = c1.text_input("Model name")
        cycle = c2.number_input("Ideal cycle time (seconds per piece)", min_value=0.01, value=30.0, step=0.5)
        d1, d2 = st.columns(2)
        unit = d1.selectbox("1 count represents", ["piece", "box", "tray", "carton", "batch", "set", "custom"], format_func=lambda x: x.title())
        custom_unit = d2.text_input("Custom unit name", placeholder="e.g. pallet", disabled=(unit != "custom"))
        pieces = st.number_input("PCS per 1 model count", min_value=1, value=1, step=1, help="Example: this model's 1 box = 20 PCS → enter 20.")
        solder_paste_thawing_required = st.checkbox(
            "This model requires solder paste thawing at the start of the working week",
            value=False,
            help="If enabled, Leader Setup will show a daily checkbox for the first model only. The workweek start day is not assumed to be Monday; the Leader confirms when thawing is actually conducted.",
        )
        mother_model_name = st.text_input(
            "Base Model for Defect Summary (optional)",
            placeholder="e.g. BASE-ABC",
            help="Use the same Base Model name for actual models that should be combined in defect summaries. Leave blank to summarize under this actual model's own name.",
        )
        allowed_lines = st.multiselect("Lines this model is allowed to run on", all_lines, format_func=lambda l: f"{l['area_name']} / {l['name']}")
        if st.form_submit_button("Add model"):
            if not mname.strip(): st.error("Model name is required.")
            elif not allowed_lines: st.error("Pick at least one line this model can run on.")
            elif unit == "custom" and not custom_unit.strip(): st.error("Enter the custom unit name.")
            else:
                try:
                    final_unit = custom_unit.strip() if unit == "custom" else unit
                    db.create_model(
                        mname.strip(), cycle, final_unit, int(pieces),
                        mother_model_name=mother_model_name.strip() or None,
                        solder_paste_thawing_required=solder_paste_thawing_required,
                    )
                    new_model = next(m for m in db.list_models() if m["name"] == mname.strip())
                    db.set_lines_for_model(new_model["id"], [l["id"] for l in allowed_lines])
                    st.success(f"Model '{mname}' added.")
                    st.rerun()
                except pymysql.err.IntegrityError:
                    st.error(f"A model named '{mname.strip()}' already exists.")
                except Exception as e:
                    st.error(f"Could not add model: {e}")

    st.markdown("#### Edit / delete a model")
    st.caption(
        "Models with production plans, model-change history, or defect transactions are archived instead of permanently deleted. "
        "Archived models disappear from new production selections but remain available in History and can be restored below."
    )
    if models:
        edit_model = st.selectbox("Model to edit", models, format_func=lambda m: m["name"], key="edit_model_select")
        current_line_ids = {l["id"] for l in db.list_lines_for_model(edit_model["id"])}
        with st.form("edit_model_form"):
            new_mname = st.text_input("Name", value=edit_model["name"])
            new_cycle = st.number_input("Ideal cycle time (s/pc)", min_value=0.01, value=float(edit_model["ideal_cycle_time_seconds"]))
            unit_options=["piece","box","tray","carton","batch","set","custom"]
            old_unit=(edit_model.get("count_unit") or "piece").lower()
            unit_idx=unit_options.index(old_unit) if old_unit in unit_options else unit_options.index("custom")
            d1,d2=st.columns(2)
            new_unit=d1.selectbox("1 count represents", unit_options, index=unit_idx, format_func=lambda x:x.title())
            old_custom=old_unit if old_unit not in unit_options else ""
            new_custom=d2.text_input("Custom unit name", value=old_custom, disabled=(new_unit!="custom"))
            new_pieces=st.number_input("PCS per 1 model count", min_value=1, value=int(edit_model.get("pieces_per_count") or 1), step=1)
            new_solder_paste_thawing_required = st.checkbox(
                "This model requires solder paste thawing at the start of the working week",
                value=bool(edit_model.get("solder_paste_thawing_required")),
                help="If enabled, Leader Setup will show a daily checkbox for the first model only. The workweek start day is not assumed to be Monday; the Leader confirms when thawing is actually conducted.",
                key=f"edit_model_solder_thawing_{edit_model['id']}",
            )
            new_mother_model_name=st.text_input(
                "Base Model for Defect Summary (optional)",
                value=(edit_model.get("mother_model_name") or ""),
                help="Use the same Base Model name for actual models that share one defect summary. Clear this field to use the actual model name.",
                key=f"edit_model_mother_{edit_model['id']}",
            )
            new_allowed_lines=st.multiselect("Lines this model is allowed to run on", all_lines, default=[l for l in all_lines if l["id"] in current_line_ids], format_func=lambda l:f"{l['area_name']} / {l['name']}")
            csave,cdel=st.columns(2)
            if csave.form_submit_button("Save changes"):
                if not new_allowed_lines: st.error("Pick at least one line this model can run on.")
                elif new_unit=="custom" and not new_custom.strip(): st.error("Enter the custom unit name.")
                else:
                    final_unit=new_custom.strip() if new_unit=="custom" else new_unit
                    db.update_model(
                        edit_model["id"], name=new_mname.strip(),
                        ideal_cycle_time_seconds=new_cycle, count_unit=final_unit,
                        pieces_per_count=int(new_pieces),
                        mother_model_name=new_mother_model_name.strip(),
                        solder_paste_thawing_required=new_solder_paste_thawing_required,
                    )
                    if admin_locked_area_id:
                        db.set_lines_for_model_in_area(edit_model["id"], admin_locked_area_id, [l["id"] for l in new_allowed_lines])
                    else:
                        db.set_lines_for_model(edit_model["id"], [l["id"] for l in new_allowed_lines])
                    st.success("Model updated.")
                    st.rerun()
            if not admin_locked_area_id:
                if cdel.form_submit_button("🗑️ Delete / archive model", type="secondary"):
                    try:
                        result = db.delete_model(edit_model["id"])
                        if result.get("action") == "archived":
                            refs = result.get("references") or {}
                            detail = ", ".join(f"{name.replace('_', ' ')}: {count}" for name, count in refs.items())
                            st.success(
                                "Model archived because it has historical records. "
                                "It is now hidden from new production selections; historical plans and reports are preserved. "
                                f"References found: {detail}."
                            )
                        elif result.get("action") == "deleted":
                            st.success("Unused model permanently deleted. No production-plan, model-change, or defect history referenced it.")
                        else:
                            st.warning("The selected model was not found; the model list may have changed. Refresh and try again.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not remove model safely: {exc}")
            else:
                st.caption("Model deletion is disabled for an Area-limited Admin because a model may be shared by other Areas.")

    if not admin_locked_area_id:
        archived_models = db.list_archived_models()
    else:
        archived_models = db.list_archived_models(admin_locked_area_id)
    if archived_models and not admin_locked_area_id:
        st.markdown("#### Archived models — restore when needed")
        st.caption("Archived models have production or defect history. They are hidden from new plan/model selectors, but all historical records remain available.")
        st.dataframe(pd.DataFrame([{
            "ID": m["id"], "Model": m["name"],
            "Ideal cycle (s/pc)": float(m["ideal_cycle_time_seconds"]),
            "Archived": "Yes",
        } for m in archived_models]), width="stretch", hide_index=True)
        restore_choice = st.selectbox(
            "Model to restore", archived_models,
            format_func=lambda m: m["name"], key="restore_archived_model_select",
        )
        if st.button("♻️ Restore model", key="restore_archived_model_button"):
            try:
                if db.restore_model(restore_choice["id"]):
                    st.success(f"Model '{restore_choice['name']}' restored and available for new plans again.")
                else:
                    st.warning("The selected model was already restored or no longer exists.")
                st.rerun()
            except Exception as exc:
                st.error(f"Could not restore model: {exc}")

    st.divider()
    st.markdown("#### 🧪 First Board / First 5 confirmation allowance")
    st.caption(
        "Set the planned downtime for confirmation for each actual model. All models default to 30 minutes. "
        "If the final OK confirmation happens after the planned downtime, only the excess interval is "
        "automatically logged as raw Andon downtime and included in OEE Availability."
    )
    if models:
        confirmation_rows = [{
            "Model ID": int(model_row["id"]),
            "Model": model_row["name"],
            "Planned downtime (min)": int(db.get_model_first_board_allowed_minutes(model_row["id"])),
        } for model_row in models]
        edited_confirmation = st.data_editor(
            pd.DataFrame(confirmation_rows),
            key="model_first_board_allowance_editor",
            hide_index=True,
            width="stretch",
            num_rows="fixed",
            disabled=["Model ID", "Model"],
            column_config={
                "Planned downtime (min)": st.column_config.NumberColumn(
                    "Planned downtime (min)", min_value=0, max_value=1440, step=1, format="%d",
                    help="Default is 30 minutes. Set 0 only when the full confirmation duration should count as downtime.",
                )
            },
        )
        if st.button("💾 Save First Board confirmation allowances", key="save_first_board_allowances"):
            try:
                for _, row in edited_confirmation.iterrows():
                    db.set_model_first_board_allowed_minutes(
                        int(row["Model ID"]), max(0, int(float(row["Planned downtime (min)"])) if not pd.isna(row["Planned downtime (min)"]) else 30)
                    )
                st.success("First Board / First 5 confirmation allowances saved.")
                st.rerun()
            except Exception as exc:
                st.error(f"Could not save First Board allowances: {exc}")
    else:
        st.info("Add a model first, then configure its confirmation allowance.")

    st.divider()
    st.markdown("#### 🛠 Standard setup allowance — first-period setup accounting")
    st.caption(
        "Set the standard setup duration for each model. New and existing models default to 30 minutes. "
        "For the first model, this allowance is used with the First Board allowance in the existing 07:00–09:00 Availability adjustment. "
        "For a later model, expected production starts at Changeover Stop + the changeover-matrix allowance + the First Board allowance. "
        "The standard-setup + First Board allowances are then subtracted from that model's first Admin planned-downtime setting before it is prorated across the full 120/160-minute basis. "
        "Actual setup after the expected start is an Availability loss; it does not move the expected target window later."
    )
    if models:
        setup_rows = [{
            "Model ID": int(model_row["id"]),
            "Model": model_row["name"],
            "Standard setup (min)": db.get_model_standard_setup_minutes(model_row["id"]),
        } for model_row in models]
        edited_setup = st.data_editor(
            pd.DataFrame(setup_rows),
            key="model_standard_setup_editor",
            hide_index=True,
            width="stretch",
            num_rows="fixed",
            disabled=["Model ID", "Model"],
            column_config={
                "Standard setup (min)": st.column_config.NumberColumn(
                    "Standard setup (min)", min_value=0.0, max_value=1440.0,
                    step=0.5, format="%.2f",
                    help="Per-model standard setup allowance. Default is 30 minutes.",
                )
            },
        )
        if st.button("💾 Save standard setup allowances", key="save_model_standard_setup"):
            try:
                for _, row in edited_setup.iterrows():
                    raw_value = row["Standard setup (min)"]
                    value = 30.0 if pd.isna(raw_value) else max(0.0, min(1440.0, round(float(raw_value), 2)))
                    db.set_model_standard_setup_minutes(int(row["Model ID"]), value)
                st.success("Standard setup allowances saved.")
                st.rerun()
            except Exception as exc:
                st.error(f"Could not save standard setup allowances: {exc}")
    else:
        st.info("Add a model first, then configure its standard setup allowance.")

    st.divider()
    st.markdown("#### 🔄 Base Model → Base Model changeover allowance matrix")
    st.caption(
        "Changeover limits are configured by the same Base Model grouping used by Defect Summary. "
        "Actual models sharing a Base Model use the same transition allowance, avoiding a separate "
        "setting for every actual-model combination. Unconfigured transitions default to 30 minutes. "
        "Only time beyond the selected allowance becomes automatic raw Andon downtime."
    )
    # The matrix is global because a Base Model may be shared by actual
    # models assigned to several Areas. Do not expose global transition
    # settings to an Area-scoped administrator.
    if admin_locked_area_id:
        base_model_names = []
        st.info("Base Model changeover allowances are global settings. Ask an unrestricted Admin to configure this matrix.")
    else:
        base_model_names = db.list_base_model_names()
    if base_model_names:
        saved_matrix = db.get_base_model_changeover_matrix(base_model_names)
        matrix_records = []
        for source_base in base_model_names:
            record = {"From Base Model": source_base}
            for target_base in base_model_names:
                record[target_base] = int(saved_matrix.get(source_base, {}).get(target_base, 30))
            matrix_records.append(record)
        matrix_columns = ["From Base Model"] + base_model_names
        edited_matrix = st.data_editor(
            pd.DataFrame(matrix_records, columns=matrix_columns),
            key="base_model_changeover_matrix_editor",
            hide_index=True,
            width="stretch",
            num_rows="fixed",
            disabled=["From Base Model"],
            column_config={
                base_name: st.column_config.NumberColumn(
                    base_name, min_value=0, max_value=1440, step=1, format="%d",
                    help=f"Planned downtime (minutes) for the transition from the row Base Model to {base_name}.",
                )
                for base_name in base_model_names
            },
        )
        if st.button("💾 Save Base Model changeover matrix", key="save_base_model_changeover_matrix"):
            try:
                matrix_to_save = {}
                for _, row in edited_matrix.iterrows():
                    source_base = str(row["From Base Model"])
                    matrix_to_save[source_base] = {}
                    for target_base in base_model_names:
                        raw = row[target_base]
                        matrix_to_save[source_base][target_base] = max(0, int(float(raw)) if not pd.isna(raw) else 30)
                db.set_base_model_changeover_matrix(matrix_to_save)
                st.success("Base Model changeover allowances saved.")
                st.rerun()
            except Exception as exc:
                st.error(f"Could not save Base Model changeover matrix: {exc}")
    else:
        st.info("Add models first. The matrix uses each model's Base Model / Defect Summary Group.")

    st.divider()
    st.markdown("#### ⏱️ Planned downtime by production period — Target & Availability")
    st.caption(
        "Enter planned downtime in minutes for each model and production period. "
        "Periods 1–5 are 120 minutes; Period 6 is 160 minutes (2h 40m). Decimal values such as 75.5 are supported. "
        "The same entries drive expected PCS targets, Performance, and Availability; the separate manual target-output table has been removed. "
        "For the first model's 07:00–09:00 period, subtract the standard-setup + First Board allowances from the Admin setting first. Accrue that adjusted amount only across the remaining 60-minute processing window (normally 08:00–09:00); an early start such as 07:50 adds 10 minutes before 08:00 without planned-downtime accrual. The existing 80-minute thawing allowance is added when checked. "
        "For a later model, expected production starts at Changeover Stop + changeover-matrix allowance + First Board allowance. The first Admin profile period is assigned to the fixed 2-hour bucket containing that expected start. "
        "Before proration, the first Admin setting is reduced by the model's standard-setup allowance + First Board allowance. Example: 79.5 − 30 − 30 = 19.5 minutes; if 60 minutes remain in the 120-minute bucket, Admin planned downtime is 19.5 × 60/120 = 9.75 minutes and planned production time is 60 − 9.75 = 50.25 minutes. "
        "Later Admin period settings are applied normally. Planned downtime accrues progressively as the target window elapses. "
        "Availability = Actual length of run ÷ Ideal uptime × 100. Actual length of run uses eligible actual RUNNING time less the prorated Admin planned-downtime deduction and Andon losses overlapping RUNNING. A late actual production start reduces the numerator; setup excess is not allowed to move the expected target start later. "
        "For the first model's 07:00–09:00 period, the standard-setup + First Board allowances reduce the Admin planned-downtime setting for both Actual Length of Run and Ideal Uptime. The adjusted amount is prorated over the remaining 60-minute processing window. "
        "All Andon events remain visible as downtime; time already outside RUNNING is not deducted twice. Overlapping Andon records are counted once."
    )
    if models:
        availability_columns = [
            "1st 2h (min)", "2nd 2h (min)", "3rd 2h (min)",
            "4th 2h (min)", "5th 2h (min)", "6th 2h 40m (min)",
        ]
        availability_records = []
        for model_row in models:
            saved = db.get_model_plan_availability_profile(model_row["id"])
            values = saved if saved is not None else [0] * 6
            record = {"Model ID": int(model_row["id"]), "Model": model_row["name"]}
            record.update({col: round(float(values[i] or 0), 2) for i, col in enumerate(availability_columns)})
            availability_records.append(record)

        availability_df = pd.DataFrame(availability_records)
        edited_availability_df = st.data_editor(
            availability_df,
            key="model_plan_availability_editor",
            hide_index=True,
            width="stretch",
            num_rows="fixed",
            disabled=["Model ID", "Model"],
            column_config={
                col: st.column_config.NumberColumn(
                    col, min_value=0.0, max_value=(160.0 if i == 5 else 120.0),
                    step=0.5, format="%.2f",
                    help=f"Planned downtime allowance in minutes for period {i + 1}.",
                )
                for i, col in enumerate(availability_columns)
            },
        )
        if st.button(
            "💾 Save planned downtime by period",
            type="primary",
            key="save_model_plan_availability_profiles",
        ):
            try:
                saved_count = 0
                limits = [120, 120, 120, 120, 120, 160]
                for _, availability_row in edited_availability_df.iterrows():
                    values = []
                    for i, col in enumerate(availability_columns):
                        raw_value = availability_row[col]
                        value = 0.0 if pd.isna(raw_value) else max(0.0, round(float(raw_value), 2))
                        values.append(min(float(limits[i]), value))
                    db.set_model_plan_availability_profile(
                        int(availability_row["Model ID"]), values
                    )
                    saved_count += 1
                st.success(f"Saved planned downtime for {saved_count} model(s).")
                st.rerun()
            except Exception as exc:
                st.error(f"Could not save planned downtime settings: {exc}")
    else:
        st.info("Add a model first, then configure its planned downtime by period here.")
    st.caption("Solder-paste thawing is an additional fixed 80-minute planned downtime on Period 1 of the first model only; it is added automatically when the Leader confirms thawing in Leader Setup.")


# ---------------------------------------------------------------------------
# Defect Codes — model-specific catalog
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Defect Codes — model-specific catalog
# ---------------------------------------------------------------------------
with tab_defects:
    st.subheader("🔍 Defect Codes by Model")
    st.caption(
        "Configure the defect types that operators can select on the Defect Summary page. "
        "Each defect code belongs to one Model and keeps its code + description."
    )

    defect_models = db.list_models_for_area(admin_locked_area_id) if admin_locked_area_id else db.list_models()
    if not defect_models:
        st.info("No Models are available for this Area yet. Configure Models and assign them to a Line first.")
    else:
        dc_model = st.selectbox("Model", defect_models, format_func=lambda m: m["name"], key="admin_defect_model")
        existing_codes = db.list_defect_codes(dc_model["id"])

        st.markdown(f"#### Defects configured for {dc_model['name']}")
        if existing_codes:
            st.dataframe(
                pd.DataFrame([{
                    "ID": d["id"],
                    "Defect Code": d["defect_code"],
                    "Description": d.get("description") or "",
                } for d in existing_codes]),
                width="stretch", hide_index=True,
            )
        else:
            st.caption("No defect codes configured for this model yet.")

        with st.form("add_defect_code", clear_on_submit=True):
            dc1, dc2 = st.columns(2)
            new_defect_code = dc1.text_input("Defect code", placeholder="e.g. SOLDER_BRIDGE")
            new_defect_desc = dc2.text_input("Description", placeholder="e.g. Solder bridge")
            if st.form_submit_button("➕ Add defect code", type="primary"):
                try:
                    db.create_defect_code(dc_model["id"], new_defect_code, new_defect_desc, user["id"])
                    st.success(f"Defect code '{new_defect_code.strip()}' added to {dc_model['name']}.")
                    st.rerun()
                except pymysql.err.IntegrityError:
                    st.error(f"Defect code '{new_defect_code.strip()}' already exists for this model.")
                except Exception as e:
                    st.error(f"Could not add defect code: {e}")

        if existing_codes:
            st.markdown("#### Remove a defect code")
            del_code = st.selectbox(
                "Defect code", existing_codes,
                format_func=lambda d: f"{d['defect_code']} — {d.get('description') or ''}".rstrip(" —"),
                key="admin_delete_defect_code",
            )
            confirm_del = st.checkbox("I understand that the catalog entry will be deleted. Existing defect logs are preserved.", key="admin_confirm_delete_defect_code")
            if st.button("🗑️ Delete defect code", disabled=not confirm_del, key="admin_delete_defect_code_btn"):
                try:
                    db.delete_defect_code(del_code["id"])
                    st.success("Defect code deleted. Existing defect logs remain in history.")
                    st.rerun()
                except Exception as e:
                    st.error(f"Could not delete defect code: {e}")

        st.markdown("#### Copy all defects to another Model")
        target_options = [m for m in defect_models if m["id"] != dc_model["id"]]
        if target_options:
            target_model = st.selectbox("Copy to Model", target_options, format_func=lambda m: m["name"], key="admin_defect_copy_target")
            st.caption("The defect code and description are copied. Existing target codes with the same code are kept unchanged.")
            if st.button("📋 Copy all defect codes", type="primary", key="admin_defect_copy_btn"):
                try:
                    result = db.copy_defect_codes(dc_model["id"], target_model["id"], user["id"])
                    st.success(f"Copied {result['added']} defect code(s) to {target_model['name']}. {result['skipped']} duplicate(s) skipped.")
                    st.rerun()
                except Exception as e:
                    st.error(f"Could not copy defect codes: {e}")
        else:
            st.caption("Create or assign another model to use the copy function.")

# ---------------------------------------------------------------------------
# PLC Test
# ---------------------------------------------------------------------------
with tab_plc_test:
    st.subheader("🧪 PLC Test")
    st.caption("Admin-only diagnostic page. Select a line and directly test its dedicated DM count register and MR reset register. The raw PLC response is shown so communication/protocol problems are visible instead of silently appearing as zero.")
    plc_lines = [l for l in db.list_lines(area_id=admin_locked_area_id) if l.get("counting_source") in ("plc","both")]
    if not plc_lines:
        st.info("No lines are configured for PLC counting. Configure PLC DM/MR under Admin → Lines.")
    else:
        test_line=st.selectbox("Line", plc_lines, format_func=lambda l:f"{l['area_name']} / {l['name']}", key="plc_test_line")
        dm=test_line.get("plc_dm_count"); mr=test_line.get("plc_mr_reset")
        st.write(f"**PLC:** `{test_line.get('plc_host') or '—'}:{test_line.get('plc_port') or 8501}`")
        c1,c2=st.columns(2)
        c1.metric("Dedicated DM — Count", f"DM{dm}" if dm is not None else "Not configured")
        c2.metric("Dedicated MR — Reset", f"MR{mr}" if mr is not None else "Not configured")
        if dm is None or mr is None or not test_line.get("plc_host"):
            st.warning("Complete the PLC IP, DM Count, and MR Reset fields under Admin → Lines first.")
        else:
            client=PLCClient(test_line["plc_host"], int(test_line["plc_port"]), timeout=2.0)
            a,b,c=st.columns(3)
            if a.button("🔎 Read DM Count", type="primary", width='stretch'):
                try:
                    raw=client.read_dm_raw(int(dm)); value=client._clean_numeric(raw)
                    if value is None: st.error(f"DM{dm} unreadable. Raw response: {raw!r}")
                    else: st.success(f"DM{dm} = {int(round(value))}")
                    st.code(raw if raw else "<empty response>", language="text")
                except PLCError as e: st.error(str(e))
            if b.button("🔎 Read MR Reset", width='stretch'):
                try:
                    raw=client.read_mr_raw(int(mr)); value=client._clean_numeric(raw)
                    if value is None: st.error(f"MR{mr} unreadable. Raw response: {raw!r}")
                    else: st.success(f"MR{mr} = {int(round(value))}")
                    st.code(raw if raw else "<empty response>", language="text")
                except PLCError as e: st.error(str(e))
            if c.button("♻️ Pulse MR Reset", width='stretch'):
                st.warning(f"This will write MR{mr}=1 then MR{mr}=0 on {test_line['plc_host']}. Use only if this MR is the intended production reset relay.")
                try:
                    client.write_mr(int(mr),1); import time; time.sleep(0.15); client.write_mr(int(mr),0)
                    st.success(f"MR{mr} reset pulse sent successfully.")
                except PLCError as e:
                    try: client.write_mr(int(mr),0)
                    except Exception: pass
                    st.error(f"Reset pulse failed: {e}")

        state=db.get_line_plc_state(test_line["id"])
        st.markdown("#### Background poller status")
        if state:
            st.write({
                "last DM value": state.get("last_raw_value"),
                "last poll": str(state.get("last_polled_at") or "—"),
                "status": "OK" if state.get("last_ok") else "ERROR",
                "message": state.get("last_message") or "—",
            })
        else:
            st.info("The background poller has not recorded a read yet.")

# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------
with tab_users:
    st.subheader("User accounts")
    areas = visible_config_areas
    users = [u for u in db.list_users() if not admin_locked_area_id or u.get("area_id") == admin_locked_area_id]
    if users:
        df = pd.DataFrame([{
            "ID": u["id"], "Username": u["username"], "Name": u["full_name"],
            "Role": auth.role_label(u["role"]),
            "Area": u["area_name"] or "— all areas —",
            "Active": bool(u["active"]),
        } for u in users])
        st.dataframe(df, width='stretch', hide_index=True)

    st.markdown("#### Add a user")
    with st.form("add_user", clear_on_submit=True):
        c1, c2 = st.columns(2)
        uname = c1.text_input("Username")
        fname = c2.text_input("Full name")
        c3, c4 = st.columns(2)
        role = c3.selectbox("Role", ["operator", "leader", "technician", "engineer", "manager", "admin"],
                             format_func=lambda r: auth.role_label(r))
        if admin_locked_area_id:
            area_choice = c4.selectbox(
                "Area", [a["name"] for a in areas], disabled=True,
                key="add_user_area_locked",
            )
        else:
            area_choice = c4.selectbox(
                "Area (area-scoped roles need one)",
                ["— all areas —"] + [a["name"] for a in areas],
            )
        pwd = st.text_input("Temporary password", type="password")
        if st.form_submit_button("Create user"):
            if not uname.strip() or not fname.strip() or not pwd:
                st.error("Username, full name, and password are all required.")
            elif role in ("operator", "leader", "technician", "engineer") and area_choice == "— all areas —":
                st.error(f"{auth.role_label(role)} accounts need a specific Area.")
            else:
                area_id = None
                if admin_locked_area_id:
                    area_id = admin_locked_area_id
                elif area_choice != "— all areas —":
                    area_id = next(a["id"] for a in areas if a["name"] == area_choice)
                try:
                    db.create_user(uname.strip(), auth.hash_password(pwd), fname.strip(),
                                    role, area_id)
                    st.success(f"User '{uname}' created.")
                    st.rerun()
                except Exception as e:
                    st.error(f"Could not create user: {e}")

    st.markdown("#### Edit a user")
    if users:
        edit_user = st.selectbox("User to edit", users, format_func=lambda u: u["username"],
                                  key="edit_user_select")
        with st.form("edit_user_form"):
            c1, c2 = st.columns(2)
            new_fname = c1.text_input("Full name", value=edit_user["full_name"])
            _role_options = ["operator", "leader", "technician", "engineer", "manager", "admin"]
            _role_index = (_role_options.index(edit_user["role"])
                            if edit_user["role"] in _role_options else 0)
            if edit_user["role"] not in _role_options:
                st.warning(f"This account's current role in the database is "
                           f"{auth.role_label(edit_user['role'])} — not a valid role. "
                           f"Pick one below and save to fix it.")
            new_role = c2.selectbox("Role", _role_options,
                                     index=_role_index,
                                     format_func=lambda r: auth.role_label(r))
            if admin_locked_area_id:
                new_area_choice = st.selectbox("Area", [a["name"] for a in areas], disabled=True, key=f"edit_user_area_locked_{edit_user['id']}")
            else:
                area_names = ["— all areas —"] + [a["name"] for a in areas]
                cur_area_idx = 0
                if edit_user["area_id"]:
                    for i, a in enumerate(areas):
                        if a["id"] == edit_user["area_id"]:
                            cur_area_idx = i + 1
                            break
                new_area_choice = st.selectbox("Area", area_names, index=cur_area_idx)
            new_active = st.checkbox("Active", value=bool(edit_user["active"]))
            new_pwd = st.text_input("Reset password (leave blank to keep current)",
                                     type="password")

            csave, cdel = st.columns(2)
            if csave.form_submit_button("Save changes"):
                if new_role in ("operator", "leader", "technician", "engineer") and new_area_choice == "— all areas —":
                    st.error(f"{auth.role_label(new_role)} accounts need a specific Area.")
                else:
                    new_area_id = None
                    if admin_locked_area_id:
                        new_area_id = admin_locked_area_id
                    elif new_area_choice != "— all areas —":
                        new_area_id = next(a["id"] for a in areas if a["name"] == new_area_choice)
                    db.update_user(edit_user["id"], full_name=new_fname.strip(), role=new_role,
                                    area_id=new_area_id, active=new_active)
                    if new_pwd:
                        db.reset_password(edit_user["id"], auth.hash_password(new_pwd))
                    st.success("User updated.")
                    st.rerun()
            if cdel.form_submit_button("🗑️ Delete user", type="secondary"):
                if edit_user["id"] == user["id"]:
                    st.error("You can't delete the account you're logged in as.")
                else:
                    try:
                        db.delete_user(edit_user["id"])
                        st.success("User deleted.")
                        st.rerun()
                    except pymysql.err.IntegrityError:
                        st.error(
                            f"Can't delete **{edit_user['username']}** — they're referenced in "
                            f"this line's production history (e.g. they started/stopped/paused "
                            f"a line, or changed a running model at some point), and deleting "
                            f"them would orphan those records. Uncheck **Active** and save "
                            f"instead — that disables their login without touching history, and "
                            f"you can still fix their name/role/area the same way."
                        )

# ------------------------------------------------------------------# Mail Alerts
# ---------------------------------------------------------------------------
with tab_mail:
    st.subheader("📧 Area-Based Production / Andon Mail Alerts")
    st.caption(
        "Each Area has its own recipients, CC list, schedule, and enable switch. "
        "All Areas still use the same shared sender account/provider configured below."
    )
    try:
        db.ensure_email_oauth_columns()
    except Exception:
        pass
    settings = db.get_email_settings() or {}
    provider = st.radio(
        "Shared email provider", ["Gmail", "Outlook.com / Microsoft Graph"],
        index=1 if str(settings.get("email_provider", "")).lower().startswith("outlook") else 0,
        horizontal=True, key="mail_provider",
    )
    provider_key = "outlook" if provider.startswith("Outlook") else "gmail"
    legacy_kwargs = {
        "recipients": settings.get("recipients") or "",
        "cc": settings.get("cc") or "",
        "send_time": settings.get("send_time"),
        "enabled": bool(settings.get("enabled")),
        "send_times": settings.get("send_times") or settings.get("send_time"),
    }

    if provider_key == "outlook":
        st.markdown("#### Shared Outlook connection")
        st.info("One Microsoft OAuth2 sender connection will be shared by all Areas. Only recipients and times vary by Area.")
        client_id = st.text_input(
            "Microsoft Application (Client) ID", value=settings.get("outlook_client_id") or "",
            placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
            help="The app must support personal Microsoft accounts and delegated Microsoft Graph Mail.Send permission.",
        )
        c1, c2 = st.columns(2)
        if c1.button("Connect Outlook", type="primary"):
            try:
                flow = __import__("outlook_oauth").begin_device_login(client_id.strip())
                st.session_state["_outlook_flow"] = flow
                st.session_state["_outlook_client_id"] = client_id.strip()
                st.success("Microsoft sign-in started. Use the code below.")
            except Exception as e:
                st.error(f"Could not start Outlook login: {e}")
        flow = st.session_state.get("_outlook_flow")
        if flow:
            st.code(flow["user_code"], language=None)
            st.write(f"Open **{flow['verification_uri']}**, enter the code, then click **Finish Outlook connection**.")
            if st.button("Finish Outlook connection"):
                try:
                    import outlook_oauth
                    account = outlook_oauth.finish_device_login(st.session_state["_outlook_client_id"], flow["flow"])
                    db.save_email_settings(
                        settings.get("sender_email") or account or "", None,
                        legacy_kwargs["recipients"], legacy_kwargs["cc"], legacy_kwargs["send_time"], legacy_kwargs["enabled"],
                        send_times=legacy_kwargs["send_times"], email_provider="outlook",
                        outlook_client_id=st.session_state["_outlook_client_id"], outlook_account=account,
                    )
                    st.session_state.pop("_outlook_flow", None)
                    st.success(f"Shared Outlook sender connected: {account or 'account authorized'}")
                    st.rerun()
                except Exception as e:
                    st.error(f"Outlook authorization failed: {e}")
        connected_account = None
        if client_id.strip():
            try:
                import outlook_oauth
                connected_account = outlook_oauth.status(client_id.strip())
            except Exception:
                pass
        if connected_account:
            st.success(f"✓ Shared Outlook account: {connected_account}")
        if c2.button("Save Outlook provider settings"):
            if not client_id.strip():
                st.error("Microsoft Client ID is required.")
            else:
                db.save_email_settings(
                    settings.get("sender_email") or connected_account or "", None,
                    legacy_kwargs["recipients"], legacy_kwargs["cc"], legacy_kwargs["send_time"], legacy_kwargs["enabled"],
                    send_times=legacy_kwargs["send_times"], email_provider="outlook",
                    outlook_client_id=client_id.strip(), outlook_account=connected_account or settings.get("outlook_account"),
                )
                st.success("Shared Outlook provider settings saved.")
                st.rerun()
        if st.button("Disconnect Outlook"):
            try:
                import outlook_oauth
                outlook_oauth.disconnect()
            except Exception as e:
                st.warning(f"OAuth disconnect returned: {e}")
            db.save_email_settings(
                settings.get("sender_email") or "", None,
                legacy_kwargs["recipients"], legacy_kwargs["cc"], legacy_kwargs["send_time"], False,
                send_times=legacy_kwargs["send_times"], email_provider="outlook",
                outlook_client_id=client_id.strip(), outlook_account=None,
            )
            st.rerun()
    else:
        st.markdown("#### Shared Gmail account")
        st.caption("Use a Gmail App Password, not the normal Gmail password. This one account sends mail for every Area.")
        sender_email = st.text_input("Sender Gmail address", value=settings.get("sender_email") or "", key="shared_sender_email")
        app_password = st.text_input("Gmail App Password", type="password", placeholder="Leave blank to keep saved password", key="shared_gmail_app_password")
        if settings.get("app_password_encrypted"):
            st.caption("🔒 A Gmail App Password is already saved.")
        if st.button("💾 Save shared Gmail account", type="primary"):
            if not sender_email.strip():
                st.error("Sender Gmail address is required.")
            elif not app_password and not settings.get("app_password_encrypted"):
                st.error("Enter a Gmail App Password.")
            else:
                enc = crypto_utils.encrypt(app_password) if app_password else None
                db.save_email_settings(
                    sender_email.strip(), enc, legacy_kwargs["recipients"], legacy_kwargs["cc"],
                    legacy_kwargs["send_time"], legacy_kwargs["enabled"],
                    send_times=legacy_kwargs["send_times"], email_provider="gmail",
                    outlook_client_id=settings.get("outlook_client_id"), outlook_account=settings.get("outlook_account"),
                )
                st.success("Shared Gmail account settings saved. Area-specific recipients and schedules are unchanged.")
                st.rerun()

    st.divider()
    st.markdown("#### Area-specific recipients and schedule")
    mail_areas = visible_config_areas
    if not mail_areas:
        st.warning("No Areas are available to configure.")
    else:
        selected_mail_area = st.selectbox("Area to configure", mail_areas, format_func=lambda a: a["name"], key="area_mail_settings_pick")
        area_mail_settings = db.get_area_email_settings(selected_mail_area["id"]) or {}
        with st.form(f"area_mail_settings_form_{selected_mail_area['id']}"):
            area_recipients = st.text_area("To (comma-separated)", value=area_mail_settings.get("recipients") or "", key=f"area_mail_to_{selected_mail_area['id']}")
            area_cc = st.text_area("CC (comma-separated, optional)", value=area_mail_settings.get("cc") or "", key=f"area_mail_cc_{selected_mail_area['id']}")
            current_times = db.email_send_times(area_mail_settings) or ["18:00"]
            area_send_times = st.text_input("Send automatically at (HH:MM; use commas for multiple times)", value=", ".join(current_times), key=f"area_mail_times_{selected_mail_area['id']}", placeholder="09:00, 11:00, 13:00")
            area_enabled = st.checkbox("Enable automatic daily email for this Area", value=bool(area_mail_settings.get("enabled")), key=f"area_mail_enabled_{selected_mail_area['id']}")
            save_area_mail = st.form_submit_button("💾 Save this Area's mail settings", type="primary")
        if save_area_mail:
            parts = [x.strip() for x in area_send_times.replace(";", ",").split(",") if x.strip()]
            if area_enabled and not area_recipients.strip():
                st.error("Add at least one To recipient or disable automatic sending for this Area.")
            elif area_enabled and not parts:
                st.error("Enter at least one send time in HH:MM format.")
            elif any(not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", x) for x in parts):
                st.error("Use valid 24-hour HH:MM times separated by commas, e.g. 09:00, 13:00.")
            else:
                db.save_area_email_settings(selected_mail_area["id"], area_recipients.strip(), area_cc.strip(), ", ".join(dict.fromkeys(parts)), area_enabled, user.get("id"))
                st.success(f"Mail settings saved for {selected_mail_area['name']}.")
                st.rerun()

        st.caption("The Production Summary email content and send schedule are scoped to the selected Area. Andon downtime details are included in the email body; no PDF is attached. The sending Google/Outlook account remains shared.")
        test_c1, test_c2 = st.columns(2)
        if provider_key == "gmail":
            if test_c1.button("Test shared Gmail SMTP connection"):
                ok, msg = mail.test_smtp_connection()
                (st.success if ok else st.error)(msg)
        else:
            if test_c1.button("Test shared Outlook connection"):
                try:
                    import outlook_oauth
                    acct = outlook_oauth.status((locals().get("client_id") or settings.get("outlook_client_id") or "").strip())
                    if acct: st.success(f"Outlook OAuth2 connected: {acct}")
                    else: st.error("Outlook is not connected. Click Connect Outlook first.")
                except Exception as e:
                    st.error(f"Outlook test failed: {e}")
        if test_c2.button(f"📧 Send test email to {selected_mail_area['name']}", type="primary"):
            ok, msg = mail.send_test_email(area_id=selected_mail_area["id"])
            (st.success if ok else st.error)(msg)

        st.divider()
        st.markdown("#### Area report preview")
        preview_date = st.date_input("Preview for date", value=ddate.today(), key="mail_preview_date")
        if st.button(f"Generate {selected_mail_area['name']} preview", key="mail_preview_btn"):
            with st.spinner("Building area-specific preview..."):
                preview_html, _ = mail.build_summary_html(preview_date, embed_logo_as_data_uri=True, area_id=selected_mail_area["id"])
            st.session_state["_mail_preview_html"] = preview_html
            st.session_state["_mail_preview_area_id"] = selected_mail_area["id"]
        if st.session_state.get("_mail_preview_html") and st.session_state.get("_mail_preview_area_id") == selected_mail_area["id"]:
            preview_src = "data:text/html;charset=utf-8;base64," + base64.b64encode(st.session_state["_mail_preview_html"].encode()).decode("ascii")
            st.iframe(preview_src, height=900)

    st.divider()
    st.markdown("#### Email send history")
    st.caption("Scheduled emails are logged per Area. 'Accepted' means Gmail SMTP or Microsoft Graph accepted the send request; it does not confirm delivery to the recipient's inbox. Use the Gmail Message-ID or Microsoft Graph request-id in the log when asking IT to trace quarantine or gateway handling.")
    try:
        logs = db.recent_email_send_logs(100)
        if logs:
            rows = [{
                "Time": r.get("sent_at"), "Trigger": r.get("trigger_type"),
                "Provider": r.get("provider") or "", "Status": r.get("status"),
                "Recipients": r.get("recipients") or "", "Message": r.get("message") or "",
            } for r in logs]
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
        else:
            st.caption("No email attempts have been recorded yet.")
    except Exception as e:
        st.warning(f"Email history is not available yet: {e}")


# ---------------------------------------------------------------------------
# Access Control — role/page permissions, with per-area overrides
# ---------------------------------------------------------------------------
with tab_access_control:
    st.subheader("🔐 Access Control")
    st.caption("Choose which pages each account role can open. Policies can be global defaults or overrides for a specific Area. Explicit permissions override the historical defaults and also control which pages appear in the left navigation.")
    if not visible_config_areas:
        st.warning("No Areas are available to configure.")
    else:
        if admin_locked_area_id:
            access_scope_label = visible_config_areas[0]["name"]
            access_scope_id = visible_config_areas[0]["id"]
            st.info(f"Area-limited Admin: changes apply only to **{access_scope_label}**.")
        else:
            scope_labels = ["Global defaults (all Areas)"] + [a["name"] for a in visible_config_areas]
            access_scope_label = st.selectbox("Policy scope", scope_labels, key="access_control_scope")
            access_scope_id = None if access_scope_label == "Global defaults (all Areas)" else next(a["id"] for a in visible_config_areas if a["name"] == access_scope_label)
        chosen_role = st.selectbox("Account type", auth.VALID_ROLES, format_func=auth.role_label, key="access_control_role")
        effective = auth.permissions_for_scope(chosen_role, access_scope_id)
        scope_token = "global" if access_scope_id is None else str(access_scope_id)
        with st.form(f"access_control_form_{scope_token}_{chosen_role}"):
            page_values = {}
            st.markdown(f"##### Pages available to {auth.role_label(chosen_role)} — {access_scope_label}")
            for page in auth.PAGE_DEFINITIONS:
                protected_admin_console = page["key"] == "admin" and chosen_role != "admin"
                page_values[page["key"]] = st.checkbox(
                    page["title"], value=(False if protected_admin_console else bool(effective.get(page["key"], False))),
                    key=f"acl_{scope_token}_{chosen_role}_{page['key']}",
                    disabled=protected_admin_console,
                    help="Only Admin accounts can open the Admin console." if protected_admin_console else None,
                )
            save_access = st.form_submit_button("💾 Save page access", type="primary")
        if save_access:
            for page in auth.PAGE_DEFINITIONS:
                allowed = page_values[page["key"]]
                if page["key"] == "admin" and chosen_role != "admin":
                    allowed = False
                db.save_role_page_permission(access_scope_id, chosen_role, page["key"], allowed, user.get("id"))
            st.success(f"Page permissions saved for {auth.role_label(chosen_role)} — {access_scope_label}.")
            st.rerun()


# ---------------------------------------------------------------------------
# MTBF & MTTR machine selection + historical monthly merge
# ---------------------------------------------------------------------------
with tab_mtbf:
    st.subheader("📊 MTBF & MTTR Monitoring")
    st.caption(
        "Select which existing Andon-registered machines are included in MTBF / MTTR monitoring. "
        "Machine names come from the Andon machine list; access is area-based."
    )

    mtbf_areas = visible_config_areas
    if not mtbf_areas:
        st.info("Add an Area first.")
    else:
        mtbf_area = st.selectbox("Area", mtbf_areas, format_func=lambda x: x["name"], key="admin_mtbf_area")
        machines = db.list_mtbf_monitoring_machines(area_id=mtbf_area["id"])
        if not machines:
            st.info("No Andon machines are registered in this Area.")
        else:
            st.markdown("#### Machines included in MTBF / MTTR")
            with st.form(f"mtbf_machine_selection_{mtbf_area['id']}"):
                selected_machine_ids = st.multiselect(
                    "Included machines",
                    machines,
                    default=[m for m in machines if bool(m.get("mtbf_enabled"))],
                    format_func=lambda m: m["machine_name"],
                    key=f"mtbf_machine_multi_{mtbf_area['id']}",
                )
                st.caption("Only the Area and Machine are shown on the MTBF & MTTR Monitoring page. Line names are hidden there.")
                if st.form_submit_button("💾 Save MTBF / MTTR machine selection", type="primary"):
                    selected = {m["id"] for m in selected_machine_ids}
                    for m in machines:
                        db.set_mtbf_machine_enabled(m["id"], m["id"] in selected, user["id"])
                    st.success("MTBF / MTTR machine selection saved.")
                    st.rerun()

            current = db.list_mtbf_monitoring_machines(area_id=mtbf_area["id"])
            st.dataframe(
                pd.DataFrame([{
                    "Machine": m["machine_name"],
                    "Included": "Yes" if bool(m.get("mtbf_enabled")) else "No",
                } for m in current]),
                width="stretch", hide_index=True,
            )

            enabled = [m for m in current if bool(m.get("mtbf_enabled"))]
            if enabled:
                st.divider()
                st.markdown("#### Historical Monthly Summary — Manual Merge")
                st.caption(
                    "Use this for previous MTBF / MTTR data. Enter one machine-month total at a time, or paste multiple rows copied from Excel. "
                    "Historical totals are stored separately and added to daily raw data for the same machine-month."
                )
                st.code("Machine\tYear\tMonth\tNo. of failures\tTotal downtime (hr)\tOperating time (hr)")

                hist_machine = st.selectbox(
                    "Machine", enabled, format_func=lambda m: m["machine_name"], key="mtbf_hist_machine"
                )
                hc1, hc2, hc3 = st.columns(3)
                hist_year = hc1.number_input("Year", min_value=2000, max_value=2100, value=ddate.today().year, step=1, key="mtbf_hist_year")
                month_names = [
                    "January", "February", "March", "April", "May", "June",
                    "July", "August", "September", "October", "November", "December"
                ]
                hist_month_name = hc2.selectbox("Month", month_names, index=ddate.today().month-1, key="mtbf_hist_month")
                hist_month = month_names.index(hist_month_name) + 1
                hh1, hh2, hh3 = st.columns(3)
                hist_fail = hh1.number_input("No. of failures", min_value=0, value=0, step=1, key="mtbf_hist_fail")
                hist_dt = hh2.number_input("Total downtime (hr)", min_value=0.0, value=0.0, step=0.01, format="%.3f", key="mtbf_hist_dt")
                hist_ot = hh3.number_input("Operating time (hr)", min_value=0.0, value=0.0, step=0.01, format="%.3f", key="mtbf_hist_ot")
                if st.button("💾 Save / Update historical month", key="mtbf_hist_save", type="primary"):
                    try:
                        db.upsert_mtbf_monthly_history(
                            hist_machine["id"], int(hist_year), hist_month,
                            int(hist_fail), float(hist_dt), float(hist_ot), user["id"]
                        )
                        st.success("Historical monthly summary saved / updated.")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Could not save historical monthly summary: {e}")

                st.markdown("##### Bulk paste from Excel")
                pasted = st.text_area(
                    "Paste rows (tab-separated; header optional)",
                    placeholder=(
                        "Cream Solder Printing Machine no. 01\t2026\t4\t1\t1.333\t1193.280\n"
                        "Chipmounter Machine no. 01\t2026\t4\t0\t0\t1193.280"
                    ),
                    height=150,
                    key="mtbf_hist_paste",
                )
                if st.button("📥 Merge pasted historical data", key="mtbf_hist_paste_save"):
                    if not pasted.strip():
                        st.warning("Paste at least one row first.")
                    else:
                        machine_map = {str(m["machine_name"]).strip().casefold(): m for m in enabled}
                        month_map = {
                            "january":1,"february":2,"march":3,"april":4,"may":5,"june":6,
                            "july":7,"august":8,"september":9,"october":10,"november":11,"december":12,
                        }
                        saved = 0; errors = []
                        for lineno, raw in enumerate(pasted.splitlines(), start=1):
                            if not raw.strip():
                                continue
                            cols = raw.split("\t")
                            if len(cols) < 6:
                                cols = [c.strip() for c in raw.split(",")]
                            if len(cols) < 6:
                                errors.append(f"Row {lineno}: expected 6 columns.")
                                continue
                            if str(cols[0]).strip().casefold() == "machine":
                                continue
                            try:
                                machine = machine_map.get(str(cols[0]).strip().casefold())
                                if not machine:
                                    raise ValueError("Machine is not enabled in this Area.")
                                year = int(float(cols[1]))
                                month_raw = str(cols[2]).strip().casefold()
                                month = month_map.get(month_raw) if not month_raw.isdigit() else int(month_raw)
                                if month not in range(1, 13):
                                    raise ValueError("Month must be 1-12 or a month name.")
                                fail = int(float(cols[3]))
                                dt = float(cols[4]); ot = float(cols[5])
                                db.upsert_mtbf_monthly_history(machine["id"], year, month, fail, dt, ot, user["id"])
                                saved += 1
                            except Exception as exc:
                                errors.append(f"Row {lineno}: {exc}")
                        if saved:
                            st.success(f"Merged {saved} historical machine-month record(s).")
                        if errors:
                            st.error("Some rows were not saved:\n" + "\n".join(errors[:20]))

# ---------------------------------------------------------------------------
# Admin-only downtime record maintenance. Official and raw Andon data are
# deliberately deleted independently so cleaning one dataset cannot silently
# remove the other.
# ---------------------------------------------------------------------------
with tab_downtime_maintenance:
    st.subheader("🗑️ Downtime Record Maintenance")
    st.warning(
        "Permanent deletion cannot be undone. Official downtime and raw Andon logs "
        "are separate records: deleting one does not automatically delete the other."
    )

    if not visible_config_areas:
        st.info("No Areas are available for this Admin account.")
    else:
        if admin_locked_area_id:
            maintenance_area_id = int(admin_locked_area_id)
            maintenance_area = visible_config_areas[0]
            st.caption(f"Area restriction: **{maintenance_area['name']}**")
        else:
            area_options = [{"id": None, "name": "All Areas"}] + visible_config_areas
            maintenance_area = st.selectbox(
                "Area filter", area_options, format_func=lambda a: a["name"],
                key="admin_downtime_maintenance_area",
            )
            maintenance_area_id = maintenance_area["id"]

        mdate1, mdate2 = st.columns(2)
        maintenance_from = mdate1.date_input(
            "Records from", value=ddate.today() - timedelta(days=90),
            key="admin_downtime_maintenance_from",
        )
        maintenance_to = mdate2.date_input(
            "Records to", value=ddate.today(), key="admin_downtime_maintenance_to",
        )
        if maintenance_from > maintenance_to:
            st.error("The start date cannot be later than the end date.")
        else:
            maintenance_start_dt = ddatetime.combine(maintenance_from, dtime.min)
            maintenance_end_dt = ddatetime.combine(maintenance_to, dtime.max)

            st.markdown("#### ✅ Official Downtime Register")
            st.caption(
                "Engineer-approved Andon and manual reports, plus legacy imports, are listed here. "
                "Deleting an Official Register row never deletes its linked Raw Andon event."
            )
            try:
                official_records = db.list_official_downtime_records(
                    area_id=maintenance_area_id,
                    date_from=maintenance_start_dt,
                    date_to=maintenance_end_dt,
                    limit=20000,
                )
            except Exception as exc:
                official_records = []
                st.error(f"Could not load official downtime records: {exc}")

            # Andon-sourced rows are now legitimate Official Register entries
            # created only after an Engineer approves a Technician-selected event.
            # Do not offer a bulk source_type='andon' cleanup here: it could
            # silently remove valid newly approved official downtime records.

            if official_records:
                official_display = pd.DataFrame([{
                    "ID": r["id"],
                    "Area": r.get("area_name") or "",
                    "Line": r.get("line_name") or "",
                    "Machine": r.get("machine_name") or "",
                    "Source": r.get("source_type") or "",
                    "Reported At": r.get("reported_at"),
                    "Status": r.get("approval_status") or "",
                    "Downtime Details": r.get("downtime_details") or "",
                    "Repair End": r.get("repair_end_at"),
                    "Technician": r.get("technician_name") or "",
                } for r in official_records])
                st.dataframe(official_display, width="stretch", hide_index=True)

                official_labels = {
                    f'#{r["id"]} · {r.get("area_name") or "Area"} / {r.get("line_name") or "Line"} / '
                    f'{r.get("machine_name") or "Machine"} · {r.get("source_type") or "source"} · '
                    f'{r.get("approval_status") or "status"} · {r.get("reported_at")}': r
                    for r in official_records
                }
                with st.form("admin_delete_official_downtime_form"):
                    selected_official_label = st.selectbox(
                        "Select official record to delete", list(official_labels),
                        key="admin_delete_official_downtime_pick",
                    )
                    confirm_official_delete = st.checkbox(
                        "I understand this permanently deletes the selected Official Downtime record.",
                        key="admin_confirm_delete_official_downtime",
                    )
                    official_delete_submit = st.form_submit_button(
                        "🗑️ Delete Official Record", type="primary"
                    )
                if official_delete_submit:
                    selected_official = official_labels[selected_official_label]
                    if not confirm_official_delete:
                        st.error("Tick the confirmation box before deleting the official record.")
                    elif db.admin_delete_official_downtime_record(selected_official["id"]):
                        st.success(f"Official downtime record #{selected_official['id']} was deleted. Any raw Andon event was retained.")
                        st.rerun()
                    else:
                        st.warning("The official record was not found. Refresh the page and try again.")
            else:
                st.info("No official downtime records found for this Area/date filter.")

            st.divider()
            st.markdown("#### 🚨 Raw Andon Logs")
            st.caption(
                "Delete raw Andon events separately. Manually entered Official Downtime reports are "
                "independent and remain in the Official Register. Legacy Andon-sourced copies can be "
                "removed using the bulk cleanup above."
            )
            try:
                raw_records = db.list_events(
                    area_id=maintenance_area_id,
                    date_from=maintenance_start_dt,
                    date_to=maintenance_end_dt,
                    limit=20000,
                )
            except Exception as exc:
                raw_records = []
                st.error(f"Could not load raw Andon events: {exc}")

            if raw_records:
                raw_display = pd.DataFrame([{
                    "ID": r["id"],
                    "Area": r.get("area_name") or "",
                    "Line": r.get("line_name") or "",
                    "Machine": r.get("machine_name") or "",
                    "Reported At": r.get("reported_at"),
                    "Stage": str(r.get("stage") or "").replace("_", " ").title(),
                    "Engineer Review Required": "Yes" if r.get("include_in_official") else "No",
                    "Engineer Status": r.get("engineer_status") or "—",
                    "Downtime Details": r.get("downtime_details") or "",
                    "Technician": r.get("technician_name") or "",
                } for r in raw_records])
                st.dataframe(raw_display, width="stretch", hide_index=True)

                raw_labels = {
                    f'#{r["id"]} · {r.get("area_name") or "Area"} / {r.get("line_name") or "Line"} / '
                    f'{r.get("machine_name") or "Machine"} · {r.get("stage") or "stage"} · {r.get("reported_at")}': r
                    for r in raw_records
                }
                with st.form("admin_delete_raw_andon_form"):
                    selected_raw_label = st.selectbox(
                        "Select raw Andon event to delete", list(raw_labels),
                        key="admin_delete_raw_andon_pick",
                    )
                    selected_raw = raw_labels[selected_raw_label]
                    confirm_raw_delete = st.checkbox(
                        "I understand this permanently deletes the selected Raw Andon event.",
                        key="admin_confirm_delete_raw_andon",
                    )
                    active_raw_confirm = st.checkbox(
                        "I additionally confirm deleting an event whose troubleshooting timer is still running, if applicable.",
                        key="admin_confirm_delete_active_raw_andon",
                    )
                    raw_delete_submit = st.form_submit_button(
                        "🗑️ Delete Raw Andon Event", type="primary"
                    )
                if raw_delete_submit:
                    if not confirm_raw_delete:
                        st.error("Tick the confirmation box before deleting the raw Andon event.")
                    elif selected_raw.get("stage") == "in_progress" and not active_raw_confirm:
                        st.error("This event is still in progress. Tick the additional active-timer confirmation to delete it.")
                    elif db.admin_delete_raw_downtime_event(
                        selected_raw["id"],
                        allow_in_progress=(selected_raw.get("stage") == "in_progress" and active_raw_confirm),
                    ):
                        st.success(
                            f"Raw Andon event #{selected_raw['id']} was deleted. "
                            "Any linked Official Downtime record was retained."
                        )
                        st.rerun()
                    else:
                        st.warning("The raw event was not found or its stage changed. Refresh the page and try again.")
            else:
                st.info("No raw Andon events found for this Area/date filter.")

