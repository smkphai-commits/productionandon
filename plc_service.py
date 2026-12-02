"""Background Keyence PLC DM totalizer polling and MR reset control."""

import threading
import time
import streamlit as st
import db
from plc import PLCClient, PLCError

_FALLBACK_INTERVAL_SEC = 2
_POLL_LOCKS = {}
_POLL_LOCKS_GUARD = threading.Lock()


def _line_poll_lock(line_id):
    with _POLL_LOCKS_GUARD:
        return _POLL_LOCKS.setdefault(int(line_id), threading.Lock())


def resolve_for_line(line):
    # Leader Setup's active production plan is the authoritative model.
    # This is critical for PLC counting: the PCS/count multiplier must come
    # from the model currently running, never from the previous line model.
    active_plan = db.active_plan_for_shift(line["id"])
    first_board = db.get_open_first_board_5(line["id"])
    if active_plan:
        model = {
            "model_id": active_plan["model_id"],
            "model_name": active_plan["model_name"],
            "ideal_cycle_time_seconds": active_plan["ideal_cycle_time_seconds"],
            "count_unit": active_plan.get("count_unit") or "piece",
            "pieces_per_count": int(active_plan.get("pieces_per_count") or 1),
            "line_id": line["id"],
            "set_at": active_plan.get("started_at"),
        }
    elif first_board:
        model = {
            "model_id": first_board["model_id"],
            "model_name": first_board["model_name"],
            "ideal_cycle_time_seconds": first_board["ideal_cycle_time_seconds"],
            "count_unit": first_board.get("count_unit") or "piece",
            "pieces_per_count": int(first_board.get("pieces_per_count") or 1),
            "line_id": line["id"],
            "set_at": first_board.get("first_board_5_started_at"),
        }
    else:
        model = db.current_model(line["id"])
    dm, mr, configured = db.resolve_plc_registers(line["id"])
    return model, dm, mr, configured


def _poll_line_unlocked(line):
    model, dm_register, mr_reset, configured = resolve_for_line(line)
    if not model:
        db.upsert_line_plc_state(line["id"], last_ok=False, last_message="No model assigned to this line yet.")
        return
    if dm_register is None or mr_reset is None:
        db.upsert_line_plc_state(line["id"], model_id=model["model_id"], dm_register=dm_register,
                                 last_ok=False, last_message="Dedicated DM count and MR reset are not configured.")
        return

    client = PLCClient(line["plc_host"], int(line["plc_port"]), timeout=1.5)
    state = db.get_line_plc_state(line["id"])
    try:
        raw = client.read_dm_raw(int(dm_register))
        value = client._clean_numeric(raw)
        if value is None:
            raise PLCError(f"DM{dm_register} returned an unreadable response: {raw!r}")
        current = int(round(value))
        previous = int(state["last_raw_value"]) if state and state.get("last_raw_value") is not None else None
        active_plan = db.active_plan_for_shift(line["id"])
        first_board = db.get_open_first_board_5(line["id"])
        production_running = bool(active_plan and db.current_line_status(line["id"]) == "running")
        first_board_running = bool(first_board and db.current_line_status(line["id"]) == "stopped")
        count_enabled = production_running or first_board_running
        if previous is not None and current > previous and count_enabled:
            delta = current - previous
            pieces = int(model.get("pieces_per_count") or 1)
            unit = model.get("count_unit") or "piece"
            if production_running:
                note = f"PLC DM{int(dm_register)} +{delta} {unit} count(s) × {pieces} PCS; Plan #{active_plan['seq']}"
            else:
                note = f"1st Board test: PLC DM{int(dm_register)} +{delta} {unit} count(s) × {pieces} PCS; Plan #{first_board['seq']}"
            db.add_count(line["id"], delta * pieces, counted_by=None, source="plc", note=note)
        elif previous is not None and current < previous:
            # PLC counter was reset/rolled over outside the app. Re-baseline.
            pass
        # Always advance the raw baseline. If the line is stopped/changeover/no-plan,
        # DM movement is intentionally not production and must not be carried into
        # the next plan as a phantom count.
        state_msg = "counted for production" if production_running else ("counted for 1st Board test" if first_board_running else "baseline only (line not running)")
        db.upsert_line_plc_state(line["id"], model_id=model["model_id"], dm_register=int(dm_register),
                                 last_raw_value=current, last_button_value=None, last_ok=True,
                                 last_message=f"DM{int(dm_register)} = {current}; previous={previous if previous is not None else 'baseline'}; {state_msg}; raw={raw.strip()!r}")
    except PLCError as e:
        db.upsert_line_plc_state(line["id"], model_id=model["model_id"], dm_register=int(dm_register),
                                 last_raw_value=state.get("last_raw_value") if state else None,
                                 last_button_value=None, last_ok=False, last_message=str(e))


def _poll_line(line):
    # The background poller and the Line Board can both request a poll.
    # Serialize per line so a simultaneous read cannot create a duplicate delta.
    with _line_poll_lock(line["id"]):
        return _poll_line_unlocked(line)


def poll_line_now(line_id):
    """Synchronously poll one PLC line once. Used by the Line Board so the
    displayed actual count is never dependent on whether the background
    thread happened to run just before the Streamlit fragment refreshed."""
    line = db.get_line(line_id)
    if not line or line.get("counting_source") not in ("plc", "both"):
        return False
    _poll_line(line)
    return True


def poll_all():
    for line in db.list_plc_enabled_lines():
        try:
            _poll_line(line)
        except Exception as e:
            try:
                db.upsert_line_plc_state(line["id"], last_ok=False, last_message=f"Unexpected poller error: {e}")
            except Exception:
                pass


def _loop():
    while True:
        try:
            poll_all()
        except Exception:
            pass
        time.sleep(_FALLBACK_INTERVAL_SEC)


@st.cache_resource
def start_poller():
    t = threading.Thread(target=_loop, daemon=True, name="PLC-DM-Poller")
    t.start()
    return t


def reset_plc_and_rebaseline(line_id, user_id, note=None, pulse_seconds=0.15):
    """Reset logical count, pulse the configured MR reset relay, then baseline DM.
    Used by both the Leader Setup "Reset count" action and the Line Board's
    "Start production" button, so the PLC's own DM totalizer — and anything
    wired to read that register directly, such as a physical line board —
    actually gets cleared, not just the app's own logical count."""
    line = db.get_line(line_id)
    db.reset_count(line_id, user_id, note=note)
    if not line or line.get("counting_source") not in ("plc", "both"):
        return True, "Count reset."
    dm, mr, configured = db.resolve_plc_registers(line_id)
    if not configured:
        return False, "Dedicated PLC DM count and MR reset are not configured."
    try:
        client = PLCClient(line["plc_host"], int(line["plc_port"]), timeout=1.5)
        client.write_mr(int(mr), 1)
        time.sleep(pulse_seconds)
        client.write_mr(int(mr), 0)
        raw = client.read_dm_raw(int(dm))
        value = client._clean_numeric(raw)
        if value is not None:
            db.upsert_line_plc_state(line_id, dm_register=int(dm), last_raw_value=int(round(value)),
                                     last_button_value=None, last_ok=True,
                                     last_message=f"Reset MR{int(mr)} pulsed; DM{int(dm)} baseline={int(round(value))}")
        return True, f"Count reset. MR{int(mr)} pulsed and DM{int(dm)} baseline refreshed."
    except PLCError as e:
        # Logical reset still succeeded. The next successful DM poll will
        # establish a safe baseline rather than generating a false delta.
        try:
            db.upsert_line_plc_state(line_id, dm_register=int(dm), last_raw_value=None,
                                     last_button_value=None, last_ok=False,
                                     last_message=f"Reset pulse failed: {e}")
        except Exception:
            pass
        return False, f"Count reset saved, but PLC reset failed: {e}"


def clear_and_rebaseline(line_id, user_id, note=None):
    # Fast logical-only reset (no PLC contact). No longer used by Start
    # production — that now calls reset_plc_and_rebaseline() so the PLC's
    # DM totalizer is actually cleared too — but kept available for any
    # caller that deliberately wants a reset with zero PLC network latency.
    db.reset_count(line_id, user_id, note=note)
    try:
        line = db.get_line(line_id)
        if line and line.get("counting_source") in ("plc", "both"):
            db.reset_plc_button_baseline(line_id)
            state = db.get_line_plc_state(line_id)
            # Keep the last DM value as the baseline if available; the next
            # poll compares from it. If no value exists yet, next poll baselines.
        return True, "Count reset. PLC baseline kept ready without waiting for the PLC."
    except Exception as e:
        return False, f"Count reset saved, but PLC baseline update failed: {e}"
