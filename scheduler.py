"""
scheduler.py — a lightweight background thread that checks, once a minute,
whether it's time to send the daily production-summary email.

Uses @st.cache_resource so the thread is only ever started ONCE per running
server process, no matter how many browser tabs/sessions connect. The thread
runs for as long as the Streamlit process itself runs — it does not depend
on any browser tab staying open.
"""

import threading
import time as time_module
from datetime import datetime, time as dt_time

import streamlit as st

import db
import mail
import mtbf_reporting
import downtime_reporting

# v176: Space out consecutive multi-Area SMTP logins so Gmail does not flag
# back-to-back scheduled dispatches at the same minute as automated burst traffic.
AREA_SEND_PACE_SECONDS = 2.5


def _report_time_hhmm(value, default="17:00"):
    """Return a MySQL TIME value as HH:MM for scheduler comparison.

    Depending on the PyMySQL/converter version, a TIME column may come back
    as datetime.time, datetime.timedelta, or a string.
    """
    if isinstance(value, dt_time):
        return value.strftime("%H:%M")
    if hasattr(value, "total_seconds"):
        secs = int(value.total_seconds()) % 86400
        return f"{secs // 3600:02d}:{(secs % 3600) // 60:02d}"
    if value:
        txt = str(value).strip()
        parts = txt.split(":")
        if len(parts) >= 2 and all(part.lstrip("-").isdigit() for part in parts[:2]):
            try:
                return f"{int(parts[0]):02d}:{int(parts[1]):02d}"
            except Exception:
                pass
    return default


def _cumulative_downtime_schedule(settings):
    """Resolve old weekly/monthly schedule columns to one weekday schedule.

    Existing monthly-only records continue to send on the default Friday using their old
    monthly_time until the Area settings are saved in the new merged UI.
    """
    weekly_enabled = bool(settings.get("weekly_enabled"))
    monthly_enabled = bool(settings.get("monthly_enabled"))
    if not (weekly_enabled or monthly_enabled):
        return False, None, 4
    configured_time = settings.get("weekly_time") if weekly_enabled else settings.get("monthly_time")
    try:
        configured_day = int(settings.get("weekly_day", 4))
    except (TypeError, ValueError):
        configured_day = 4
    if configured_day < 0 or configured_day > 4:
        configured_day = 4
    return True, _report_time_hhmm(configured_time), configured_day


def _loop():
    while True:
        try:
            settings = db.get_email_settings() or {}
            now = datetime.now()
            slot = now.strftime("%H:%M")

            # Daily production + Andon summary is routed independently for
            # each area. Sender credentials/provider stay shared globally.
            sent_in_cycle = 0
            for area_settings in db.list_area_email_settings(enabled_only=True):
                area_id = int(area_settings["area_id"])
                try:
                    schedules = db.email_send_times(area_settings)
                    if slot not in schedules:
                        continue
                    already_sent = (
                        area_settings.get("last_sent_date") == now.date()
                        and area_settings.get("last_sent_slot") == slot
                    )
                    if already_sent:
                        continue

                    if sent_in_cycle > 0:
                        time_module.sleep(AREA_SEND_PACE_SECONDS)
                    ok, msg = mail.send_daily_summary(send_time=now, area_id=area_id)
                    sent_in_cycle += 1
                    # Record the slot even on failure so one bad recipient does
                    # not trigger duplicate retries every 30 seconds. Failure
                    # is retained in Email Send History for diagnosis.
                    db.mark_area_email_sent_slot(area_id, now.date(), slot)
                    area_name = area_settings.get("area_name") or f"Area {area_id}"
                    provider = settings.get("email_provider") or "gmail"
                    subject = f"SMK-PH Daily Production Summary - {area_name} - {now:%Y-%m-%d %H:%M}"
                    db.log_email_send(
                        "scheduled_area", provider, subject,
                        ", ".join(x for x in [area_settings.get("recipients") or "", area_settings.get("cc") or ""] if x),
                        "accepted" if ok else "failed", msg or "",
                    )
                except Exception as area_exc:
                    try:
                        db.mark_area_email_sent_slot(area_id, now.date(), slot)
                        area_name = area_settings.get("area_name") or f"Area {area_id}"
                        db.log_email_send(
                            "scheduled_area", settings.get("email_provider") or "gmail",
                            f"SMK-PH Daily Production Summary - {area_name} - {now:%Y-%m-%d %H:%M}",
                            area_settings.get("recipients") or "", "failed",
                            f"Area scheduler exception: {type(area_exc).__name__}: {area_exc}",
                        )
                    except Exception:
                        pass

            # ---------------------------------------------------------------
            # One merged cumulative-monthly downtime report. It is sent on
            # the Area's selected weekday (Monday-Friday) and covers the first
            # of the month through today.
            # Old monthly-only settings are treated as enabled so existing Areas
            # retain a schedule after the weekly/monthly merge.
            # ---------------------------------------------------------------
            for r in db.list_downtime_reporting_settings(enabled_only=True):
                try:
                    area_id = int(r["area_id"])
                    merged_enabled, weekly_slot, weekly_day = _cumulative_downtime_schedule(r)
                    if merged_enabled and now.weekday() == weekly_day:
                        if slot == weekly_slot and r.get("last_weekly_sent_date") != now.date():
                            if sent_in_cycle > 0:
                                time_module.sleep(AREA_SEND_PACE_SECONDS)
                            try:
                                downtime_reporting.send_report(area_id, "weekly", target_date=now.date())
                                sent_in_cycle += 1
                            finally:
                                # Mark the attempt even on failure to avoid duplicate
                                # mail attempts every 30 seconds for one schedule slot.
                                db.mark_downtime_weekly_sent(area_id, now.date())
                except Exception as downtime_exc:
                    try:
                        db.log_downtime_reporting(
                            r.get("area_id"), "scheduler", now.strftime("%Y-%m-%d %H:%M"),
                            (settings or {}).get("email_provider") or "gmail", None,
                            r.get("recipients") or "", "failed",
                            f"Scheduler exception: {type(downtime_exc).__name__}: {downtime_exc}",
                        )
                    except Exception:
                        pass

            # ---------------------------------------------------------------
            # Independent MTBF / MTTR weekly reporting scheduler.
            # MTBF weekly reports remain scheduled every Friday at their configured time.
            # Monthly email reporting is intentionally disabled; monthly data
            # is delivered as an attachment to the weekly report.
            # ---------------------------------------------------------------
            for r in db.list_mtbf_reporting_settings(enabled_only=True):
                try:
                    area_id = r["area_id"]
                    if r.get("weekly_enabled") and now.weekday() == 4:
                        wt = r.get("weekly_time")
                        wslot = _report_time_hhmm(wt)
                        if slot == wslot and r.get("last_weekly_sent_date") != now.date():
                            if sent_in_cycle > 0:
                                time_module.sleep(AREA_SEND_PACE_SECONDS)
                            ok, msg = mtbf_reporting.send_report(area_id, "weekly", target_date=now.date())
                            sent_in_cycle += 1
                            if ok:
                                db.mark_mtbf_weekly_sent(area_id, now.date())
                except Exception as report_exc:
                    try:
                        db.log_mtbf_reporting(
                            r.get("area_id"), "scheduler", now.strftime("%Y-%m-%d"),
                            ((settings or {}).get("email_provider") or "gmail"), None,
                            r.get("recipients") or "", "failed",
                            f"Scheduler exception: {type(report_exc).__name__}: {report_exc}",
                        )
                    except Exception:
                        pass
        except Exception as e:
            try:
                db.log_email_send("scheduled", None, None, None, "failed", f"Scheduler exception: {type(e).__name__}: {e}")
            except Exception:
                pass
        time_module.sleep(30)


@st.cache_resource
def start_scheduler():
    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    return t
