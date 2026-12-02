"""
db.py — all database schema + queries for the Production Monitoring Board.
MariaDB/MySQL via pymysql, pooled with DBUtils.

Hierarchy: Area -> Line. Users belong to one Area (operator/leader) or are
unrestricted (admin). Which lines are actually running "today" is a
day-by-day choice a Leader makes (see active_lines), each with its own
confirmed/edited shift start time — since not every line starts at 7am.
"""

import os
import hashlib
from decimal import Decimal, InvalidOperation
from contextlib import contextmanager
from datetime import datetime, date, timedelta

import pymysql
from dbutils.pooled_db import PooledDB
from dotenv import load_dotenv

load_dotenv()

DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
DB_PORT = int(os.getenv("DB_PORT", "3306"))
DB_USER = os.getenv("DB_USER", "root")
DB_PASSWORD = os.getenv("DB_PASSWORD", "")
DB_NAME = os.getenv("DB_NAME", "production_andon")

_pool = None


def get_pool():
    global _pool
    if _pool is None:
        _pool = PooledDB(
            creator=pymysql,
            maxconnections=20,
            mincached=2,
            maxcached=5,
            blocking=True,
            host=DB_HOST,
            port=DB_PORT,
            user=DB_USER,
            password=DB_PASSWORD,
            database=DB_NAME,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=True,
        )
    return _pool


@contextmanager
def get_conn():
    conn = get_pool().connection()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def get_cursor():
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            yield cur
        finally:
            cur.close()


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def init_db():
    """Create the database (if needed) and all tables. Safe to call on every
    app start from every tablet."""
    admin_conn = pymysql.connect(
        host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASSWORD,
        charset="utf8mb4", autocommit=True,
    )
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS {DB_NAME} "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
    finally:
        admin_conn.close()

    with get_cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS areas (
                id INT AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(120) NOT NULL UNIQUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS `lines` (
                id INT AUTO_INCREMENT PRIMARY KEY,
                area_id INT NOT NULL,
                name VARCHAR(120) NOT NULL,
                shift_start_time TIME NOT NULL DEFAULT '07:00:00',
                window_minutes INT NOT NULL DEFAULT 60,
                shift_length_minutes INT NOT NULL DEFAULT 480,
                active TINYINT(1) NOT NULL DEFAULT 1,
                tap_unit VARCHAR(40) NOT NULL DEFAULT 'piece',
                pieces_per_tap INT NOT NULL DEFAULT 1,
                plc_dm_count INT NULL,
                plc_mr_reset INT NULL,
                oee_enabled TINYINT(1) NOT NULL DEFAULT 0,
                planning_enabled TINYINT(1) NOT NULL DEFAULT 1,
                first_board_5_required TINYINT(1) NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE CASCADE,
                UNIQUE KEY uniq_area_line (area_id, name)
            ) ENGINE=InnoDB
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS models (
                id INT AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(120) NOT NULL UNIQUE,
                mother_model_name VARCHAR(120) NULL,
                ideal_cycle_time_seconds DECIMAL(10,3) NOT NULL,
                count_unit VARCHAR(40) NOT NULL DEFAULT 'piece',
                pieces_per_count INT NOT NULL DEFAULT 1,
                is_active TINYINT(1) NOT NULL DEFAULT 1,
                solder_paste_thawing_required TINYINT(1) NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB
        """)

        # Model-specific capacity profile for the plan/output visual only.
        # OEE and performance calculations continue to use ideal cycle time.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS model_plan_capacity_settings (
                model_id INT NOT NULL PRIMARY KEY,
                period_1_pcs INT NOT NULL DEFAULT 0,
                period_2_pcs INT NOT NULL DEFAULT 0,
                period_3_pcs INT NOT NULL DEFAULT 0,
                period_4_pcs INT NOT NULL DEFAULT 0,
                period_5_pcs INT NOT NULL DEFAULT 0,
                period_6_pcs INT NOT NULL DEFAULT 0,
                -- TIMESTAMP is used here for compatibility with older MySQL/MariaDB
                -- versions used by the production installation. DATETIME defaults
                -- to CURRENT_TIMESTAMP are not accepted by all supported versions.
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE
            ) ENGINE=InnoDB
        """)

        # Per-model planned downtime allowance for the six Availability periods.
        # Periods 1–5 are 120 minutes; period 6 is 160 minutes.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS model_plan_availability_settings (
                model_id INT NOT NULL PRIMARY KEY,
                period_1_minutes DECIMAL(8,2) NOT NULL DEFAULT 0.00,
                period_2_minutes DECIMAL(8,2) NOT NULL DEFAULT 0.00,
                period_3_minutes DECIMAL(8,2) NOT NULL DEFAULT 0.00,
                period_4_minutes DECIMAL(8,2) NOT NULL DEFAULT 0.00,
                period_5_minutes DECIMAL(8,2) NOT NULL DEFAULT 0.00,
                period_6_minutes DECIMAL(8,2) NOT NULL DEFAULT 0.00,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE
            ) ENGINE=InnoDB
        """)

        # Older v154 installations stored planned-downtime minutes as integers.
        # Convert only the six setting columns to DECIMAL so values such as 75.5
        # can be saved without touching any production history or count records.
        for _period_column in (
            "period_1_minutes", "period_2_minutes", "period_3_minutes",
            "period_4_minutes", "period_5_minutes", "period_6_minutes",
        ):
            cur.execute(
                "SELECT DATA_TYPE AS data_type FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME='model_plan_availability_settings' "
                "AND COLUMN_NAME=%s",
                (DB_NAME, _period_column),
            )
            _period_column_info = cur.fetchone()
            if _period_column_info and str(_period_column_info.get("data_type", "")).lower() != "decimal":
                cur.execute(
                    f"ALTER TABLE model_plan_availability_settings "
                    f"MODIFY {_period_column} DECIMAL(8,2) NOT NULL DEFAULT 0.00"
                )

        # Per-model First Board / First 5 confirmation allowance. Existing and
        # newly created models default to 30 minutes unless Admin changes it.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS model_first_board_settings (
                model_id INT NOT NULL PRIMARY KEY,
                allowed_minutes INT NOT NULL DEFAULT 30,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE
            ) ENGINE=InnoDB
        """)
        cur.execute("""
            INSERT IGNORE INTO model_first_board_settings (model_id, allowed_minutes)
            SELECT id, 30 FROM models
        """)

        # Per-model standard setup allowance used only by the 07:00–09:00
        # first production period's Performance time budget. New and existing
        # models default to 30 minutes; Availability is not changed by this.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS model_standard_setup_settings (
                model_id INT NOT NULL PRIMARY KEY,
                setup_minutes DECIMAL(8,2) NOT NULL DEFAULT 30.00,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE
            ) ENGINE=InnoDB
        """)
        cur.execute("""
            INSERT IGNORE INTO model_standard_setup_settings (model_id, setup_minutes)
            SELECT id, 30.00 FROM models
        """)

        # Changeover limits are keyed by the same Base Model group used by
        # Defect Summary (mother_model_name, falling back to actual model name).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS base_model_changeover_settings (
                pair_key CHAR(64) NOT NULL PRIMARY KEY,
                from_base_model VARCHAR(120) NOT NULL,
                to_base_model VARCHAR(120) NOT NULL,
                allowed_minutes INT NOT NULL DEFAULT 30,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            ) ENGINE=InnoDB
        """)

        # Keep an older/partially-created capacity table compatible with the
        # TIMESTAMP definition above. This is a metadata-only conversion of the
        # audit column; no capacity values or production records are changed.
        cur.execute("""
            SELECT DATA_TYPE AS data_type
            FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA=%s AND TABLE_NAME='model_plan_capacity_settings'
              AND COLUMN_NAME='updated_at'
        """, (DB_NAME,))
        _capacity_updated_at = cur.fetchone()
        if _capacity_updated_at and str(_capacity_updated_at.get('data_type', '')).lower() != 'timestamp':
            cur.execute(
                "ALTER TABLE model_plan_capacity_settings "
                "MODIFY updated_at TIMESTAMP NOT NULL "
                "DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
            )

        # Which models are allowed to run on which line — a model can only be
        # selected as a line's running model if it has a row here first.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS line_models (
                line_id INT NOT NULL,
                model_id INT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (line_id, model_id),
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE
            ) ENGINE=InnoDB
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INT AUTO_INCREMENT PRIMARY KEY,
                username VARCHAR(80) NOT NULL UNIQUE,
                password_hash VARBINARY(255) NOT NULL,
                full_name VARCHAR(150) NOT NULL,
                role ENUM('operator','leader','technician','engineer','manager','admin') NOT NULL,
                area_id INT NULL,
                active TINYINT(1) NOT NULL DEFAULT 1,
                tap_unit VARCHAR(40) NOT NULL DEFAULT 'piece',
                pieces_per_tap INT NOT NULL DEFAULT 1,
                plc_dm_count INT NULL,
                plc_mr_reset INT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE SET NULL
            ) ENGINE=InnoDB
        """)

        # Which model a line is running, and when that started — the "current
        # model" for a line is whichever row has the latest set_at <= now.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS line_model_log (
                id INT AUTO_INCREMENT PRIMARY KEY,
                line_id INT NOT NULL,
                model_id INT NOT NULL,
                set_at DATETIME NOT NULL,
                set_by INT NULL,
                note VARCHAR(255) NULL,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE,
                FOREIGN KEY (set_by) REFERENCES users(id),
                INDEX idx_line_time (line_id, set_at)
            ) ENGINE=InnoDB
        """)

        # Running / paused / stopped state for a line, over time — the
        # "current status" is whichever row has the latest changed_at <= now.
        # A line with NO rows at all defaults to 'running' (keeps old
        # behavior for lines that predate this feature). Target calculation
        # only accrues time while status = 'running', so changing a model
        # (which inserts an automatic 'stopped' row) forces an explicit
        # Start on the Line Board before the new model's target starts
        # counting up.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS line_status_log (
                id INT AUTO_INCREMENT PRIMARY KEY,
                line_id INT NOT NULL,
                status ENUM('running','paused','stopped') NOT NULL,
                changed_at DATETIME NOT NULL,
                changed_by INT NULL,
                note VARCHAR(255) NULL,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                FOREIGN KEY (changed_by) REFERENCES users(id),
                INDEX idx_line_time (line_id, changed_at)
            ) ENGINE=InnoDB
        """)

        # ------------------------------------------------------------------
        # Production planning queue + changeover timeline
        # ------------------------------------------------------------------
        cur.execute("""
            CREATE TABLE IF NOT EXISTS production_plans (
                id INT AUTO_INCREMENT PRIMARY KEY,
                line_id INT NOT NULL,
                seq INT NOT NULL,
                model_id INT NOT NULL,
                planned_qty INT NOT NULL,
                status ENUM('pending','active','done','cancelled') NOT NULL DEFAULT 'pending',
                created_by INT NULL,
                created_at DATETIME NOT NULL,
                started_at DATETIME NULL,
                completed_at DATETIME NULL,
                first_board_5_started_at DATETIME NULL,
                first_board_5_result ENUM('pending','ok','ng') NOT NULL DEFAULT 'pending',
                first_board_5_confirmed_at DATETIME NULL,
                first_board_5_duration_seconds INT NULL,
                first_board_5_confirmed_by INT NULL,
                first_board_checked TINYINT(1) NOT NULL DEFAULT 0,
                first_five_checked TINYINT(1) NOT NULL DEFAULT 0,
                first_board_5_remarks TEXT NULL,
                solder_paste_thawing_applied TINYINT(1) NOT NULL DEFAULT 0,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                FOREIGN KEY (model_id) REFERENCES models(id),
                FOREIGN KEY (created_by) REFERENCES users(id),
                INDEX idx_plan_line_status (line_id, status, seq),
                INDEX idx_plan_line_created (line_id, created_at)
            ) ENGINE=InnoDB
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS changeovers (
                id INT AUTO_INCREMENT PRIMARY KEY,
                line_id INT NOT NULL,
                from_plan_id INT NULL,
                to_plan_id INT NULL,
                stopped_at DATETIME NOT NULL,
                changeover_done_at DATETIME NULL,
                production_started_at DATETIME NULL,
                duration_seconds INT NULL,
                stopped_by INT NULL,
                changeover_done_by INT NULL,
                production_started_by INT NULL,
                first_board_5_result ENUM('pending','ok','ng') NOT NULL DEFAULT 'pending',
                first_board_5_confirmed_at DATETIME NULL,
                first_board_5_confirmed_by INT NULL,
                note VARCHAR(255) NULL,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                FOREIGN KEY (from_plan_id) REFERENCES production_plans(id) ON DELETE SET NULL,
                FOREIGN KEY (to_plan_id) REFERENCES production_plans(id) ON DELETE SET NULL,
                FOREIGN KEY (stopped_by) REFERENCES users(id),
                FOREIGN KEY (changeover_done_by) REFERENCES users(id),
                FOREIGN KEY (production_started_by) REFERENCES users(id),
                FOREIGN KEY (first_board_5_confirmed_by) REFERENCES users(id),
                INDEX idx_changeover_line_time (line_id, stopped_at)
            ) ENGINE=InnoDB
        """)

        # Which lines are actually running "today" (a Leader's daily choice),
        # each with its own confirmed/edited shift start time for that day —
        # not every line starts at 7am, and starts can shift day to day.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS active_lines (
                area_id INT NOT NULL,
                line_id INT NOT NULL,
                activated_on DATE NOT NULL,
                activated_by INT NULL,
                shift_start_override TIME NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (line_id, activated_on),
                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE CASCADE,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                FOREIGN KEY (activated_by) REFERENCES users(id),
                INDEX idx_area_day (area_id, activated_on)
            ) ENGINE=InnoDB
        """)

        # One row per tap (or per manual correction) — gives a full audit
        # trail and lets counts be attributed to whichever hourly window
        # `counted_at` actually falls inside.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS product_counts (
                id INT AUTO_INCREMENT PRIMARY KEY,
                line_id INT NOT NULL,
                counted_at DATETIME NOT NULL,
                qty INT NOT NULL DEFAULT 1,
                counted_by INT NULL,
                source ENUM('tap','manual') NOT NULL DEFAULT 'tap',
                note VARCHAR(255) NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                FOREIGN KEY (counted_by) REFERENCES users(id),
                INDEX idx_line_time (line_id, counted_at)
            ) ENGINE=InnoDB
        """)

        # A "reset" marks a point in time after which older taps stop
        # counting toward actual — used to zero a line's count out for a new
        # cycle/run without deleting the underlying tap history. Every
        # actual-count query clips its start to the most recent reset.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS count_reset_log (
                id INT AUTO_INCREMENT PRIMARY KEY,
                line_id INT NOT NULL,
                reset_at DATETIME NOT NULL,
                reset_by INT NULL,
                note VARCHAR(255) NULL,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                FOREIGN KEY (reset_by) REFERENCES users(id),
                INDEX idx_line_time (line_id, reset_at)
            ) ENGINE=InnoDB
        """)

        # Single-row global PLC defaults — the fallback DM register / MR
        # clear relay used for any line that doesn't have its own dedicated
        # registers configured in line_plc_registers below.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS plc_settings (
                id INT PRIMARY KEY DEFAULT 1,
                default_dm_register INT NOT NULL DEFAULT 100,
                default_mr_clear_relay INT NOT NULL DEFAULT 0,
                poll_interval_sec INT NOT NULL DEFAULT 10,
                is_paused TINYINT(1) NOT NULL DEFAULT 0
            ) ENGINE=InnoDB
        """)
        cur.execute("SELECT COUNT(*) AS c FROM plc_settings")
        if cur.fetchone()["c"] == 0:
            cur.execute("INSERT IGNORE INTO plc_settings (id) VALUES (1)")

        # Per-line dedicated DM register + MR clear relay. A NULL value on
        # either column means "use the global default from plc_settings" —
        # this is the fallback behavior. A line only gets a row here once
        # an Admin explicitly gives it its own dedicated registers.
        #
        # Registers live on the line, not the model: the DM/MR pair is
        # wired to a physical PLC counter mounted on that line, and stays
        # the same no matter which model is currently running there — only
        # an Admin changing the line's own wiring/config should ever change
        # it.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS line_plc_registers (
                line_id INT PRIMARY KEY,
                dm_register INT NULL,
                mr_clear_relay INT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE
            ) ENGINE=InnoDB
        """)

        # Per-line PLC polling state — tracks the raw cumulative register
        # value the poller last saw for this line, and which model was
        # active + which register that baseline belongs to. model_id is
        # kept for diagnostics only (which model was running at last poll);
        # it does NOT drive re-baselining anymore, since the register no
        # longer depends on the model — only a register change or a counter
        # rollover should re-baseline. Also doubles as the last-poll
        # diagnostics the Admin page shows.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS line_plc_state (
                line_id INT PRIMARY KEY,
                model_id INT NULL,
                dm_register INT NULL,
                last_raw_value BIGINT NULL,
                last_button_value TINYINT NULL,
                last_polled_at DATETIME NULL,
                last_ok TINYINT(1) NULL,
                last_message VARCHAR(255) NULL,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE
            ) ENGINE=InnoDB
        """)

        # Single-row settings table for the daily production-summary email
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_settings (
                id INT PRIMARY KEY DEFAULT 1,
                sender_email VARCHAR(255) NULL,
                app_password_encrypted TEXT NULL,
                recipients TEXT NULL,
                cc TEXT NULL,
                send_time TIME NULL,
                send_times TEXT NULL,
                enabled TINYINT(1) NOT NULL DEFAULT 0,
                last_sent_date DATE NULL,
                last_sent_slot VARCHAR(5) NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            ) ENGINE=InnoDB
        """)

        # Per-area recipients and send slots for the daily Andon/production
        # summary. The credentials/provider remain in the single shared
        # email_settings row; these rows only control routing and schedule.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS area_email_settings (
                area_id INT PRIMARY KEY,
                recipients TEXT NULL,
                cc TEXT NULL,
                send_times TEXT NULL,
                enabled TINYINT(1) NOT NULL DEFAULT 0,
                last_sent_date DATE NULL,
                last_sent_slot VARCHAR(5) NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE CASCADE
            ) ENGINE=InnoDB
        """)

        # Per-role/per-area page permissions. area_id=0 represents the global
        # default policy; area-specific rows override it for that area.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS role_page_access (
                area_id INT NOT NULL DEFAULT 0,
                role VARCHAR(32) NOT NULL,
                page_key VARCHAR(80) NOT NULL,
                allowed TINYINT(1) NOT NULL DEFAULT 0,
                updated_by INT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (area_id, role, page_key)
            ) ENGINE=InnoDB
        """)

        # Backward-compatible email schedule columns for multiple daily send times.
        # Existing installations keep the original send_time as a compatibility value.
        for _alter in (
            "ALTER TABLE email_settings ADD COLUMN send_times TEXT NULL AFTER send_time",
            "ALTER TABLE email_settings ADD COLUMN last_sent_slot VARCHAR(5) NULL AFTER last_sent_date",
        ):
            try:
                cur.execute(_alter)
            except Exception:
                pass


        # One-time compatibility migration: create disabled per-Area routing
        # rows from the legacy global setup. Do NOT copy the old global
        # recipients into every Area: that would continue emailing people who
        # are not affiliated with all Areas. Admin must assign each Area its
        # own recipients before enabling its schedule. The original global row
        # is left intact as a reference/backup, and send times are carried over
        # as a convenience only.
        cur.execute("SELECT COUNT(*) AS c FROM area_email_settings")
        _area_mail_count = int((cur.fetchone() or {}).get("c") or 0)
        if _area_mail_count == 0:
            cur.execute("SELECT send_time, send_times FROM email_settings WHERE id=1")
            _old_mail = cur.fetchone() or {}
            _old_times = _old_mail.get("send_times")
            if not _old_times and _old_mail.get("send_time"):
                _old_times = str(_old_mail.get("send_time"))[:5]
            _old_times = _old_times or "18:00"
            cur.execute("SELECT id FROM areas")
            for _area_row in cur.fetchall():
                cur.execute("""INSERT IGNORE INTO area_email_settings
                    (area_id, recipients, cc, send_times, enabled)
                    VALUES (%s, '', '', %s, 0)""",
                    (_area_row["id"], _old_times))


        # Email delivery history: records every scheduled/manual attempt.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_send_log (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                sent_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                trigger_type VARCHAR(32) NOT NULL,
                provider VARCHAR(32) NULL,
                subject VARCHAR(255) NULL,
                recipients TEXT NULL,
                status VARCHAR(20) NOT NULL,
                message TEXT NULL,
                INDEX idx_email_send_log_sent_at (sent_at)
            ) ENGINE=InnoDB
        """)

        # ------------------------------------------------------------------
        # Andon machine + downtime workflow tables (merged into the same DB)
        # ------------------------------------------------------------------
        cur.execute("""
            CREATE TABLE IF NOT EXISTS oee_defects (
                id INT AUTO_INCREMENT PRIMARY KEY,
                line_id INT NOT NULL,
                hour_start DATETIME NOT NULL,
                defect_qty INT NOT NULL DEFAULT 0,
                entered_by INT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                FOREIGN KEY (entered_by) REFERENCES users(id) ON DELETE SET NULL,
                UNIQUE KEY uniq_oee_defect_hour (line_id, hour_start),
                INDEX idx_oee_defect_line_time (line_id, hour_start)
            ) ENGINE=InnoDB
        """)

        # Keep OEE audit timestamps as DATETIME for compatibility with older
        # MySQL/MariaDB versions that permit only one CURRENT_TIMESTAMP column
        # per table.  The CREATE TABLE above is already compatible, and this
        # ALTER also normalizes an oee_defects table created by an older build.
        cur.execute("""
            ALTER TABLE oee_defects
            MODIFY created_at DATETIME NOT NULL,
            MODIFY updated_at DATETIME NOT NULL
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS machines (
                id INT AUTO_INCREMENT PRIMARY KEY,
                line_id INT NOT NULL,
                name VARCHAR(120) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                UNIQUE KEY uniq_machine (line_id, name)
            ) ENGINE=InnoDB
        """)

        # ------------------------------------------------------------------
        # MTBF / MTTR raw daily monitoring + historical monthly baseline
        # ------------------------------------------------------------------
        # Machine membership is separate from the Andon machine table. The
        # machine itself remains an Andon machine; Admin decides which of
        # those machines participate in MTBF / MTTR monitoring.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mtbf_monitoring_machines (
                machine_id INT PRIMARY KEY,
                enabled TINYINT(1) NOT NULL DEFAULT 1,
                updated_by INT NULL,
                updated_at DATETIME NOT NULL,
                FOREIGN KEY (machine_id) REFERENCES machines(id) ON DELETE CASCADE,
                FOREIGN KEY (updated_by) REFERENCES users(id) ON DELETE SET NULL
            ) ENGINE=InnoDB
        """)

        # One raw record per included machine per calendar day.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mtbf_daily_records (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                machine_id INT NOT NULL,
                record_date DATE NOT NULL,
                failures INT NOT NULL DEFAULT 0,
                downtime_hours DECIMAL(12,3) NOT NULL DEFAULT 0,
                operating_hours DECIMAL(12,3) NOT NULL DEFAULT 0,
                entered_by INT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                FOREIGN KEY (machine_id) REFERENCES machines(id) ON DELETE CASCADE,
                FOREIGN KEY (entered_by) REFERENCES users(id) ON DELETE SET NULL,
                UNIQUE KEY uniq_mtbf_daily_machine_date (machine_id, record_date),
                INDEX idx_mtbf_daily_date (record_date),
                INDEX idx_mtbf_daily_machine_date (machine_id, record_date)
            ) ENGINE=InnoDB
        """)

        # Independent MTBF / MTTR email reporting configuration.  This is
        # intentionally separate from the Andon / Production alert scheduler:
        # each Area has its own recipients, weekly/monthly switches, and send
        # times, while the existing email transport credentials are reused.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mtbf_reporting_settings (
                id INT AUTO_INCREMENT PRIMARY KEY,
                area_id INT NOT NULL UNIQUE,
                weekly_enabled TINYINT(1) NOT NULL DEFAULT 0,
                weekly_time TIME NOT NULL DEFAULT '17:00:00',
                monthly_enabled TINYINT(1) NOT NULL DEFAULT 0,
                monthly_time TIME NOT NULL DEFAULT '17:00:00',
                recipients TEXT NULL,
                cc TEXT NULL,
                updated_by INT NULL,
                updated_at DATETIME NOT NULL,
                last_weekly_sent_date DATE NULL,
                last_monthly_sent_period CHAR(7) NULL,
                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE CASCADE,
                FOREIGN KEY (updated_by) REFERENCES users(id) ON DELETE SET NULL
            ) ENGINE=InnoDB
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS mtbf_reporting_log (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                area_id INT NULL,
                report_type VARCHAR(20) NOT NULL,
                report_period VARCHAR(30) NOT NULL,
                provider VARCHAR(32) NULL,
                subject VARCHAR(255) NULL,
                recipients TEXT NULL,
                status VARCHAR(20) NOT NULL,
                message TEXT NULL,
                sent_at DATETIME NOT NULL,
                INDEX idx_mtbf_reporting_log_area_time (area_id, sent_at),
                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE SET NULL
            ) ENGINE=InnoDB
        """)

        # Manual monthly baseline/import for data that predates this module.
        # These values are additive with daily raw data, which supports a
        # historical month being continued with live daily entries.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mtbf_monthly_history (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                machine_id INT NOT NULL,
                period_year INT NOT NULL,
                period_month TINYINT NOT NULL,
                failures INT NOT NULL DEFAULT 0,
                downtime_hours DECIMAL(12,3) NOT NULL DEFAULT 0,
                operating_hours DECIMAL(12,3) NOT NULL DEFAULT 0,
                entered_by INT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                FOREIGN KEY (machine_id) REFERENCES machines(id) ON DELETE CASCADE,
                FOREIGN KEY (entered_by) REFERENCES users(id) ON DELETE SET NULL,
                UNIQUE KEY uniq_mtbf_monthly_machine_period (machine_id, period_year, period_month),
                INDEX idx_mtbf_monthly_period (period_year, period_month)
            ) ENGINE=InnoDB
        """)

        # ------------------------------------------------------------------
        # Model-specific defect catalog + defect transaction log
        # ------------------------------------------------------------------
        # Defect codes belong to a model.  Deleting a code must NOT delete
        # historical defect transactions, so defect_logs keeps a snapshot of
        # the code/description and the FK is SET NULL.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS defect_codes (
                id INT AUTO_INCREMENT PRIMARY KEY,
                model_id INT NOT NULL,
                defect_code VARCHAR(80) NOT NULL,
                description VARCHAR(255) NULL,
                created_by INT NULL,
                created_at DATETIME NOT NULL,
                FOREIGN KEY (model_id) REFERENCES models(id) ON DELETE CASCADE,
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL,
                UNIQUE KEY uniq_defect_model_code (model_id, defect_code),
                INDEX idx_defect_codes_model (model_id)
            ) ENGINE=InnoDB
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS defect_logs (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                area_id INT NOT NULL,
                line_id INT NOT NULL,
                plan_id INT NULL,
                model_id INT NOT NULL,
                defect_code_id INT NULL,
                defect_code VARCHAR(80) NOT NULL,
                description VARCHAR(255) NULL,
                quantity INT NOT NULL DEFAULT 1,
                logged_by INT NULL,
                notes TEXT NULL,
                created_at DATETIME NOT NULL,
                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE CASCADE,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                FOREIGN KEY (plan_id) REFERENCES production_plans(id) ON DELETE SET NULL,
                FOREIGN KEY (model_id) REFERENCES models(id),
                FOREIGN KEY (defect_code_id) REFERENCES defect_codes(id) ON DELETE SET NULL,
                FOREIGN KEY (logged_by) REFERENCES users(id) ON DELETE SET NULL,
                INDEX idx_defect_logs_area_time (area_id, created_at),
                INDEX idx_defect_logs_model_time (model_id, created_at),
                INDEX idx_defect_logs_plan (plan_id),
                INDEX idx_defect_logs_line_time (line_id, created_at)
            ) ENGINE=InnoDB
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS downtime_events (
                id INT AUTO_INCREMENT PRIMARY KEY,
                area_id INT NOT NULL,
                line_id INT NOT NULL,
                machine_id INT NOT NULL,
                stage ENUM(
                    'open', 'in_progress', 'stopped', 'leader_signed',
                    'engineer_review', 'manager_review', 'approved', 'raw_closed'
                ) NOT NULL DEFAULT 'open',
                reported_by INT NOT NULL,
                reported_at DATETIME NOT NULL,
                technician_id INT NULL,
                start_at DATETIME NULL,
                stop_at DATETIME NULL,
                downtime_details TEXT NULL,
                action_taken TEXT NULL,
                leader_signed_by INT NULL,
                leader_signed_name VARCHAR(150) NULL,
                leader_signed_at DATETIME NULL,
                engineer_id INT NULL,
                engineer_status ENUM('pending','confirmed','rejected') NULL,
                engineer_comment TEXT NULL,
                engineer_at DATETIME NULL,
                manager_id INT NULL,
                manager_status ENUM('pending','approved','rejected') NULL,
                manager_comment TEXT NULL,
                manager_at DATETIME NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE CASCADE,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                FOREIGN KEY (machine_id) REFERENCES machines(id) ON DELETE CASCADE,
                FOREIGN KEY (reported_by) REFERENCES users(id),
                FOREIGN KEY (technician_id) REFERENCES users(id),
                FOREIGN KEY (leader_signed_by) REFERENCES users(id),
                FOREIGN KEY (engineer_id) REFERENCES users(id),
                FOREIGN KEY (manager_id) REFERENCES users(id),
                INDEX idx_downtime_line_time (line_id, reported_at),
                INDEX idx_downtime_stage (stage)
            ) ENGINE=InnoDB
        """)

        # Official downtime register: Engineer-approved manual reports and
        # Technician-selected Andon events approved by an Engineer. The source
        # Andon event remains in downtime_events for Raw Andon audit history.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS official_downtime_reports (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                area_id INT NOT NULL,
                line_id INT NOT NULL,
                machine_id INT NOT NULL,
                source_type ENUM('manual','andon','legacy') NOT NULL DEFAULT 'manual',
                source_event_id INT NULL,
                reported_at DATETIME NOT NULL,
                reported_by_name VARCHAR(150) NULL,
                leader_name VARCHAR(150) NULL,
                time_responded DATETIME NULL,
                repair_start_at DATETIME NULL,
                repair_end_at DATETIME NOT NULL,
                downtime_details TEXT NOT NULL,
                action_taken TEXT NULL,
                technician_name VARCHAR(150) NULL,
                created_by INT NULL,
                engineer_id INT NULL,
                approval_status ENUM('pending','approved','rejected','legacy_imported') NOT NULL DEFAULT 'pending',
                engineer_comment TEXT NULL,
                engineer_at DATETIME NULL,
                legacy_import_key CHAR(64) NULL,
                source_file_name VARCHAR(255) NULL,
                legacy_machine_name VARCHAR(120) NULL,
                legacy_section VARCHAR(80) NULL,
                legacy_source_sheet VARCHAR(80) NULL,
                legacy_source_row INT NULL,
                legacy_area_name VARCHAR(120) NULL,
                legacy_month VARCHAR(20) NULL,
                legacy_remarks TEXT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE CASCADE,
                FOREIGN KEY (line_id) REFERENCES `lines`(id) ON DELETE CASCADE,
                FOREIGN KEY (machine_id) REFERENCES machines(id) ON DELETE CASCADE,
                FOREIGN KEY (source_event_id) REFERENCES downtime_events(id) ON DELETE SET NULL,
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL,
                FOREIGN KEY (engineer_id) REFERENCES users(id) ON DELETE SET NULL,
                UNIQUE KEY uniq_official_source_event (source_event_id),
                UNIQUE KEY uniq_official_legacy_import_key (legacy_import_key),
                INDEX idx_official_area_reported (area_id, reported_at),
                INDEX idx_official_status (approval_status),
                INDEX idx_official_machine_reported (machine_id, reported_at)
            ) ENGINE=InnoDB
        """)

        # Separate area-based schedule/recipients for official downtime reports.
        # Sending uses the shared Gmail/Outlook transport configured in Mail Alerts.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS downtime_reporting_settings (
                id INT AUTO_INCREMENT PRIMARY KEY,
                area_id INT NOT NULL UNIQUE,
                weekly_enabled TINYINT(1) NOT NULL DEFAULT 0,
                weekly_time TIME NOT NULL DEFAULT '17:00:00',
                weekly_day TINYINT NOT NULL DEFAULT 4,
                monthly_enabled TINYINT(1) NOT NULL DEFAULT 0,
                monthly_time TIME NOT NULL DEFAULT '17:00:00',
                recipients TEXT NULL,
                cc TEXT NULL,
                updated_by INT NULL,
                updated_at DATETIME NOT NULL,
                last_weekly_sent_date DATE NULL,
                last_monthly_sent_period CHAR(7) NULL,
                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE CASCADE,
                FOREIGN KEY (updated_by) REFERENCES users(id) ON DELETE SET NULL
            ) ENGINE=InnoDB
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS downtime_reporting_log (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                area_id INT NULL,
                report_type VARCHAR(20) NOT NULL,
                report_period VARCHAR(40) NOT NULL,
                provider VARCHAR(32) NULL,
                subject VARCHAR(255) NULL,
                recipients TEXT NULL,
                status VARCHAR(20) NOT NULL,
                message TEXT NULL,
                sent_at DATETIME NOT NULL,
                INDEX idx_downtime_reporting_log_area_time (area_id, sent_at),
                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE SET NULL
            ) ENGINE=InnoDB
        """)

        _run_migrations(cur)

    _bootstrap_admin()


def _run_migrations(cur):
    """Patch columns onto tables that already existed from an earlier version
    of this schema. `CREATE TABLE IF NOT EXISTS` above is a no-op for a table
    that's already there, so an installation that first ran before a column
    was introduced (e.g. `users.area_id`, added when Areas/Leaders were
    introduced) would otherwise be stuck missing it forever. Safe to run on
    every startup — each check only ALTERs when the column is actually absent."""
    # Expand the role enum when upgrading an older production-monitoring DB.
    cur.execute("""
        SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA=%s AND TABLE_NAME='users' AND COLUMN_NAME='role'
    """, (DB_NAME,))
    role_row = cur.fetchone()
    if role_row and not all(x in role_row["t"] for x in ("technician", "engineer", "manager")):
        # Remove legacy reason-code field; this data is no longer used.
        try:
            cur.execute("ALTER TABLE downtime_events DROP COLUMN reason_code")
        except Exception:
            pass


        cur.execute("""ALTER TABLE users MODIFY COLUMN role
                       ENUM('operator','leader','technician','engineer','manager','admin') NOT NULL""")

    # Existing installations need PLC source support because DM deltas are
    # stored as their own auditable product-count source.
    cur.execute("""SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS
                   WHERE TABLE_SCHEMA=%s AND TABLE_NAME='product_counts'
                   AND COLUMN_NAME='source'""", (DB_NAME,))
    source_row = cur.fetchone()
    if source_row and "'plc'" not in source_row["t"]:
        cur.execute("""ALTER TABLE product_counts MODIFY COLUMN source
                       ENUM('tap','manual','plc') NOT NULL DEFAULT 'tap'""")

    column_checks = [
        ("users", "area_id", "ADD COLUMN area_id INT NULL AFTER role"),
        ("downtime_reporting_settings", "weekly_day", "ADD COLUMN weekly_day TINYINT NOT NULL DEFAULT 4 AFTER weekly_time"),
        ("official_downtime_reports", "leader_name", "ADD COLUMN leader_name VARCHAR(150) NULL AFTER reported_by_name"),
        ("official_downtime_reports", "legacy_import_key", "ADD COLUMN legacy_import_key CHAR(64) NULL AFTER engineer_at"),
        ("official_downtime_reports", "source_file_name", "ADD COLUMN source_file_name VARCHAR(255) NULL AFTER legacy_import_key"),
        ("official_downtime_reports", "legacy_machine_name", "ADD COLUMN legacy_machine_name VARCHAR(120) NULL AFTER source_file_name"),
        ("official_downtime_reports", "legacy_section", "ADD COLUMN legacy_section VARCHAR(80) NULL AFTER legacy_machine_name"),
        ("official_downtime_reports", "legacy_source_sheet", "ADD COLUMN legacy_source_sheet VARCHAR(80) NULL AFTER legacy_section"),
        ("official_downtime_reports", "legacy_source_row", "ADD COLUMN legacy_source_row INT NULL AFTER legacy_source_sheet"),
        ("official_downtime_reports", "legacy_area_name", "ADD COLUMN legacy_area_name VARCHAR(120) NULL AFTER legacy_source_row"),
        ("official_downtime_reports", "legacy_month", "ADD COLUMN legacy_month VARCHAR(20) NULL AFTER legacy_area_name"),
        ("official_downtime_reports", "legacy_remarks", "ADD COLUMN legacy_remarks TEXT NULL AFTER legacy_month"),
        ("models", "mother_model_name", "ADD COLUMN mother_model_name VARCHAR(120) NULL AFTER name"),
        ("models", "is_active", "ADD COLUMN is_active TINYINT(1) NOT NULL DEFAULT 1 AFTER pieces_per_count"),
        ("models", "solder_paste_thawing_required", "ADD COLUMN solder_paste_thawing_required TINYINT(1) NOT NULL DEFAULT 0 AFTER is_active"),
        ("lines", "window_minutes", "ADD COLUMN window_minutes INT NOT NULL DEFAULT 60"),
        ("lines", "shift_length_minutes", "ADD COLUMN shift_length_minutes INT NOT NULL DEFAULT 480"),
        ("lines", "active", "ADD COLUMN active TINYINT(1) NOT NULL DEFAULT 1"),
        ("lines", "tap_unit", "ADD COLUMN tap_unit VARCHAR(40) NOT NULL DEFAULT 'piece'"),
        ("lines", "pieces_per_tap", "ADD COLUMN pieces_per_tap INT NOT NULL DEFAULT 1"),
        ("active_lines", "shift_start_override", "ADD COLUMN shift_start_override TIME NULL"),
        ("line_model_log", "note", "ADD COLUMN note VARCHAR(255) NULL"),
        ("lines", "counting_source",
         "ADD COLUMN counting_source ENUM('manual','plc','both') NOT NULL DEFAULT 'manual'"),
        ("lines", "plc_host", "ADD COLUMN plc_host VARCHAR(64) NULL"),
        ("lines", "plc_port", "ADD COLUMN plc_port INT NOT NULL DEFAULT 8501"),
        ("lines", "plc_button_mr", "ADD COLUMN plc_button_mr INT NOT NULL DEFAULT 0"),
        ("lines", "plc_dm_count", "ADD COLUMN plc_dm_count INT NULL"),
        ("lines", "plc_mr_reset", "ADD COLUMN plc_mr_reset INT NULL"),
        ("lines", "oee_enabled", "ADD COLUMN oee_enabled TINYINT(1) NOT NULL DEFAULT 0"),
        ("lines", "planning_enabled", "ADD COLUMN planning_enabled TINYINT(1) NOT NULL DEFAULT 1"),
        ("lines", "first_board_5_required", "ADD COLUMN first_board_5_required TINYINT(1) NOT NULL DEFAULT 0"),
        ("changeovers", "first_board_5_result", "ADD COLUMN first_board_5_result ENUM('pending','ok','ng') NOT NULL DEFAULT 'pending'"),
        ("changeovers", "first_board_5_confirmed_at", "ADD COLUMN first_board_5_confirmed_at DATETIME NULL"),
        ("changeovers", "first_board_5_confirmed_by", "ADD COLUMN first_board_5_confirmed_by INT NULL"),
        ("changeovers", "operator_remarks", "ADD COLUMN operator_remarks TEXT NULL"),
        ("machines", "is_system_generated", "ADD COLUMN is_system_generated TINYINT(1) NOT NULL DEFAULT 0"),
        ("downtime_events", "system_generated", "ADD COLUMN system_generated TINYINT(1) NOT NULL DEFAULT 0"),
        ("downtime_events", "auto_source", "ADD COLUMN auto_source VARCHAR(40) NULL"),
        ("downtime_events", "auto_source_id", "ADD COLUMN auto_source_id BIGINT NULL"),
        ("downtime_events", "operator_remarks", "ADD COLUMN operator_remarks TEXT NULL"),
        ("production_plans", "first_board_downtime_handled", "ADD COLUMN first_board_downtime_handled TINYINT(1) NOT NULL DEFAULT 0"),
        ("production_plans", "first_board_5_started_at", "ADD COLUMN first_board_5_started_at DATETIME NULL"),
        ("production_plans", "first_board_5_result", "ADD COLUMN first_board_5_result ENUM('pending','ok','ng') NOT NULL DEFAULT 'pending'"),
        ("production_plans", "first_board_5_confirmed_at", "ADD COLUMN first_board_5_confirmed_at DATETIME NULL"),
        ("production_plans", "first_board_5_duration_seconds", "ADD COLUMN first_board_5_duration_seconds INT NULL"),
        ("production_plans", "first_board_5_confirmed_by", "ADD COLUMN first_board_5_confirmed_by INT NULL"),
        ("production_plans", "first_board_checked", "ADD COLUMN first_board_checked TINYINT(1) NOT NULL DEFAULT 0"),
        ("production_plans", "first_five_checked", "ADD COLUMN first_five_checked TINYINT(1) NOT NULL DEFAULT 0"),
        ("production_plans", "first_board_5_remarks", "ADD COLUMN first_board_5_remarks TEXT NULL"),
        ("production_plans", "solder_paste_thawing_applied", "ADD COLUMN solder_paste_thawing_applied TINYINT(1) NOT NULL DEFAULT 0 AFTER first_board_5_remarks"),
        ("models", "count_unit", "ADD COLUMN count_unit VARCHAR(40) NOT NULL DEFAULT 'piece'"),
        ("models", "pieces_per_count", "ADD COLUMN pieces_per_count INT NOT NULL DEFAULT 1"),
        # line_plc_state predates several of its own columns on older
        # installs — CREATE TABLE IF NOT EXISTS silently skips a table that
        # already exists, so any column added to it after go-live needs an
        # explicit check here too, same as every other table above.
        ("line_plc_state", "model_id", "ADD COLUMN model_id INT NULL"),
        ("line_plc_state", "dm_register", "ADD COLUMN dm_register INT NULL"),
        ("line_plc_state", "last_raw_value", "ADD COLUMN last_raw_value BIGINT NULL"),
        ("line_plc_state", "last_button_value", "ADD COLUMN last_button_value TINYINT NULL"),
        ("line_plc_state", "last_polled_at", "ADD COLUMN last_polled_at DATETIME NULL"),
        ("line_plc_state", "last_ok", "ADD COLUMN last_ok TINYINT(1) NULL"),
        ("line_plc_state", "last_message", "ADD COLUMN last_message VARCHAR(255) NULL"),
    ]
    for table, column, alter_clause in column_checks:
        cur.execute("""
            SELECT COUNT(*) AS c FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME=%s
        """, (DB_NAME, table, column))
        if cur.fetchone()["c"] == 0:
            cur.execute(f"ALTER TABLE `{table}` {alter_clause}")

    # Legacy Excel history has a distinct provenance and status. It is treated
    # as official historical data without pretending an Engineer approved it.
    cur.execute("""SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS
                   WHERE TABLE_SCHEMA=%s AND TABLE_NAME='official_downtime_reports'
                     AND COLUMN_NAME='source_type'""", (DB_NAME,))
    _source_enum = cur.fetchone()
    if _source_enum and "'legacy'" not in _source_enum["t"]:
        cur.execute("""ALTER TABLE official_downtime_reports MODIFY COLUMN source_type
                       ENUM('manual','andon','legacy') NOT NULL DEFAULT 'manual'""")

    cur.execute("""SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS
                   WHERE TABLE_SCHEMA=%s AND TABLE_NAME='official_downtime_reports'
                     AND COLUMN_NAME='approval_status'""", (DB_NAME,))
    _approval_enum = cur.fetchone()
    if _approval_enum and "'legacy_imported'" not in _approval_enum["t"]:
        cur.execute("""ALTER TABLE official_downtime_reports MODIFY COLUMN approval_status
                       ENUM('pending','approved','rejected','legacy_imported') NOT NULL DEFAULT 'pending'""")

    cur.execute("""SELECT COUNT(*) AS c FROM information_schema.STATISTICS
                   WHERE TABLE_SCHEMA=%s AND TABLE_NAME='official_downtime_reports'
                     AND INDEX_NAME='uniq_official_legacy_import_key'""", (DB_NAME,))
    if not cur.fetchone()["c"]:
        cur.execute("ALTER TABLE official_downtime_reports ADD UNIQUE KEY uniq_official_legacy_import_key (legacy_import_key)")

    # Upgrade the old per-line register table into the new explicit LINE fields.
    # Existing dedicated values are copied once; the new application never uses
    # global PLC defaults or the old push-button MR field for production counts.
    cur.execute("""
        UPDATE `lines` l
        JOIN line_plc_registers r ON r.line_id=l.id
        SET l.plc_dm_count=COALESCE(l.plc_dm_count,r.dm_register),
            l.plc_mr_reset=COALESCE(l.plc_mr_reset,r.mr_clear_relay)
        WHERE l.plc_dm_count IS NULL OR l.plc_mr_reset IS NULL
    """)

    cur.execute("""
        SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA=%s AND TABLE_NAME='lines' AND COLUMN_NAME='counting_source'
    """, (DB_NAME,))
    source_row = cur.fetchone()
    if source_row and "'both'" not in source_row["t"]:
        cur.execute("""ALTER TABLE `lines` MODIFY COLUMN counting_source
                       ENUM('manual','plc','both') NOT NULL DEFAULT 'manual'""")

    # product_counts.source needs a 'plc' option for auto-polled counts —
    # CREATE TABLE IF NOT EXISTS won't widen an ENUM on a table that already
    # exists, so check the live column definition and MODIFY it if it's
    # still the old two-value enum from before PLC integration.
    cur.execute("""
        SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA=%s AND TABLE_NAME='product_counts' AND COLUMN_NAME='source'
    """, (DB_NAME,))
    row = cur.fetchone()
    if row and "'plc'" not in row["t"]:
        cur.execute(
            "ALTER TABLE product_counts MODIFY COLUMN source "
            "ENUM('tap','manual','plc') NOT NULL DEFAULT 'tap'"
        )

    # Same story for users.role: if this table was created before 'leader'
    # existed as a role, its live ENUM on some installs is still just
    # ('operator','admin') — CREATE TABLE IF NOT EXISTS won't have widened
    # it. Trying to save role='leader' against that column silently fails
    # in non-strict SQL mode (stored as ''), which looks like "the role
    # just won't save." Widen it here so it matches the code's expectations.
    cur.execute("""
        SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA=%s AND TABLE_NAME='users' AND COLUMN_NAME='role'
    """, (DB_NAME,))
    row = cur.fetchone()
    if row and "'leader'" not in row["t"]:
        cur.execute(
            "ALTER TABLE users MODIFY COLUMN role "
            "ENUM('operator','leader','admin') NOT NULL"
        )

    # `lines.area_id` is a special case: every query joins/filters on it, so
    # a bare NULL column would make existing lines silently vanish from every
    # list (inner join on areas). If it's missing, add it nullable, backfill
    # every existing line into a real Area (creating one if none exist yet),
    # then tighten it to NOT NULL now that every row has a value.
    cur.execute("""
        SELECT COUNT(*) AS c FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA=%s AND TABLE_NAME='lines' AND COLUMN_NAME='area_id'
    """, (DB_NAME,))
    if cur.fetchone()["c"] == 0:
        cur.execute("ALTER TABLE `lines` ADD COLUMN area_id INT NULL AFTER id")
        cur.execute("SELECT id FROM areas ORDER BY id LIMIT 1")
        row = cur.fetchone()
        if row:
            default_area_id = row["id"]
        else:
            cur.execute("INSERT INTO areas (name) VALUES (%s)", ("Default Area",))
            default_area_id = cur.lastrowid
        cur.execute("UPDATE `lines` SET area_id=%s WHERE area_id IS NULL", (default_area_id,))
        cur.execute("ALTER TABLE `lines` MODIFY COLUMN area_id INT NOT NULL")


    # MTBF reporting tables are created above; normalize legacy settings/log
    # timestamp columns when an older partially-created version exists.
    for table, column, alter_clause in [
        ("mtbf_reporting_settings", "updated_at", "MODIFY updated_at DATETIME NOT NULL"),
        ("mtbf_reporting_log", "sent_at", "MODIFY sent_at DATETIME NOT NULL"),
    ]:
        cur.execute("""
            SELECT COUNT(*) AS c FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME=%s
        """, (DB_NAME, table, column))
        if cur.fetchone()["c"]:
            cur.execute(f"ALTER TABLE `{table}` {alter_clause}")

    # Idempotency key: each First Board or Changeover can create at most one
    # automatic Andon downtime event. Multiple NULL pairs remain allowed for
    # ordinary manually raised events in MySQL/MariaDB.
    cur.execute("""
        SELECT COUNT(*) AS c FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA=%s AND TABLE_NAME='downtime_events'
          AND INDEX_NAME='uniq_auto_downtime_source'
    """, (DB_NAME,))
    if cur.fetchone()["c"] == 0:
        cur.execute("""ALTER TABLE downtime_events
                       ADD UNIQUE KEY uniq_auto_downtime_source (auto_source, auto_source_id)""")

    # Give each line a hidden, system-managed process machine. Automated
    # setup/confirmation downtime is line-level and must not be attributed to
    # an arbitrary real production machine. Normal user machine pickers hide it.
    cur.execute("""UPDATE machines SET is_system_generated=1
                   WHERE name='SYSTEM - LINE PROCESS'""")
    cur.execute("""INSERT IGNORE INTO machines (line_id, name, is_system_generated)
                   SELECT id, 'SYSTEM - LINE PROCESS', 1 FROM `lines`""")

    # Andon events always remain in downtime_events. The Technician's flag
    # controls whether Engineer approval is required. If approved, the same
    # event is also copied to official_downtime_reports with source_event_id.
    cur.execute("""
        SELECT COUNT(*) AS c FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA=%s AND TABLE_NAME='downtime_events'
          AND COLUMN_NAME='include_in_official'
    """, (DB_NAME,))
    if not cur.fetchone()["c"]:
        cur.execute("ALTER TABLE downtime_events ADD COLUMN include_in_official TINYINT(1) NOT NULL DEFAULT 0 AFTER action_taken")

    # Add an explicit terminal state for Andon records that the Leader signs
    # off as raw-only. These events are complete, but they were NOT approved
    # by an Engineer and must not be represented as Engineer-approved.
    cur.execute("""
        SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA=%s AND TABLE_NAME='downtime_events' AND COLUMN_NAME='stage'
    """, (DB_NAME,))
    stage_row = cur.fetchone()
    if stage_row and "'raw_closed'" not in stage_row["t"]:
        cur.execute("""ALTER TABLE downtime_events MODIFY COLUMN stage
                       ENUM('open','in_progress','stopped','leader_signed',
                            'engineer_review','manager_review','approved','raw_closed')
                       NOT NULL DEFAULT 'open'""")

    # Older versions sent every Leader-signed Andon record to Engineer Review.
    # Move non-selected records out of that queue because they do not require
    # approval. Keep each raw event and its timestamps. For still-pending rows,
    # clear the unused approval fields; rejected rows retain their Engineer
    # decision/comment as historical audit information.
    cur.execute("""
        UPDATE downtime_events
        SET stage='raw_closed',
            engineer_id=IF(engineer_status='pending',NULL,engineer_id),
            engineer_comment=IF(engineer_status='pending',NULL,engineer_comment),
            engineer_at=IF(engineer_status='pending',NULL,engineer_at),
            engineer_status=IF(engineer_status='pending',NULL,engineer_status)
        WHERE stage='engineer_review'
          AND COALESCE(include_in_official,0)=0
    """)

    # No unapproved or ongoing Andon events are synchronized at startup.
    # New Official Register copies are created only inside engineer_decide()
    # after explicit Engineer approval. A guarded, idempotent historical
    # backfill runs below for events already Engineer-confirmed by older builds.

    # Manager approval is retired. Any previously Engineer-confirmed rows that
    # were waiting only for Manager approval are now complete.
    cur.execute("""
        UPDATE downtime_events SET stage='approved'
        WHERE stage='manager_review' AND engineer_status='confirmed'
    """)

    # One-time, idempotent reconciliation for technician-selected Andon events
    # that were already Engineer-confirmed by older builds but were not copied
    # into the Official Register. Existing linked records are left untouched.
    # Only completed, non-system-generated events with include_in_official=1
    # qualify; the source downtime_events row is never altered or deleted.
    cur.execute("""INSERT IGNORE INTO official_downtime_reports
                   (area_id, line_id, machine_id, source_type, source_event_id,
                    reported_at, reported_by_name, leader_name,
                    time_responded, repair_start_at, repair_end_at,
                    downtime_details, action_taken, technician_name,
                    created_by, engineer_id, approval_status,
                    engineer_comment, engineer_at, created_at, updated_at)
                   SELECT e.area_id, e.line_id, e.machine_id, 'andon', e.id,
                          e.reported_at,
                          COALESCE(NULLIF(ur.full_name,''), ur.username),
                          e.leader_signed_name,
                          e.start_at, e.start_at, e.stop_at,
                          TRIM(e.downtime_details), e.action_taken,
                          COALESCE(NULLIF(ut.full_name,''), ut.username),
                          COALESCE(e.technician_id, e.reported_by),
                          e.engineer_id, 'approved', e.engineer_comment,
                          e.engineer_at,
                          COALESCE(e.engineer_at, e.stop_at),
                          COALESCE(e.engineer_at, e.stop_at)
                   FROM downtime_events e
                   LEFT JOIN users ur ON ur.id=e.reported_by
                   LEFT JOIN users ut ON ut.id=e.technician_id
                   WHERE e.stage='approved'
                     AND e.engineer_status='confirmed'
                     AND COALESCE(e.include_in_official,0)=1
                     AND COALESCE(e.system_generated,0)=0
                     AND e.reported_at IS NOT NULL
                     AND e.start_at IS NOT NULL
                     AND e.stop_at IS NOT NULL
                     AND e.stop_at>=e.start_at
                     AND e.stop_at>e.reported_at
                     AND TRIM(COALESCE(e.downtime_details,''))<>''""")


def _bootstrap_admin():
    import auth
    with get_cursor() as cur:
        cur.execute("SELECT COUNT(*) AS c FROM users")
        if cur.fetchone()["c"] == 0:
            cur.execute(
                "INSERT INTO users (username, password_hash, full_name, role, area_id, active) "
                "VALUES (%s, %s, %s, 'admin', NULL, 1)",
                ("admin", auth.hash_password("admin123"), "System Administrator"),
            )


# ---------------------------------------------------------------------------
# Areas
# ---------------------------------------------------------------------------

def list_areas():
    with get_cursor() as cur:
        cur.execute("SELECT * FROM areas ORDER BY name")
        return cur.fetchall()


def get_area(area_id):
    with get_cursor() as cur:
        cur.execute("SELECT * FROM areas WHERE id=%s", (area_id,))
        return cur.fetchone()


def create_area(name):
    with get_cursor() as cur:
        cur.execute("INSERT INTO areas (name) VALUES (%s)", (name,))


def rename_area(area_id, name):
    with get_cursor() as cur:
        cur.execute("UPDATE areas SET name=%s WHERE id=%s", (name, area_id))


def delete_area(area_id):
    with get_cursor() as cur:
        cur.execute("DELETE FROM areas WHERE id=%s", (area_id,))


# ---------------------------------------------------------------------------
# Lines
# ---------------------------------------------------------------------------

def list_lines(area_id=None, active_only=False):
    query = "SELECT l.*, a.name AS area_name FROM `lines` l JOIN areas a ON a.id = l.area_id"
    clauses, params = [], []
    if area_id is not None:
        clauses.append("l.area_id=%s"); params.append(area_id)
    if active_only:
        clauses.append("l.active=1")
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY a.name, l.name"
    with get_cursor() as cur:
        cur.execute(query, params)
        return cur.fetchall()


def get_line(line_id):
    with get_cursor() as cur:
        cur.execute("""
            SELECT l.*, a.name AS area_name FROM `lines` l
            JOIN areas a ON a.id = l.area_id WHERE l.id=%s
        """, (line_id,))
        return cur.fetchone()


def create_line(area_id, name, shift_start_time, window_minutes, shift_length_minutes,
               tap_unit="piece", pieces_per_tap=1):
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO `lines` (area_id, name, shift_start_time, window_minutes, shift_length_minutes, tap_unit, pieces_per_tap) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (area_id, name, shift_start_time, window_minutes, shift_length_minutes, tap_unit, pieces_per_tap),
        )


def update_line(line_id, name=None, shift_start_time=None, window_minutes=None,
                 shift_length_minutes=None, active=None, tap_unit=None, pieces_per_tap=None,
                 oee_enabled=None, planning_enabled=None, first_board_5_required=None):
    fields, params = [], []
    if name is not None:
        fields.append("name=%s"); params.append(name)
    if shift_start_time is not None:
        fields.append("shift_start_time=%s"); params.append(shift_start_time)
    if window_minutes is not None:
        fields.append("window_minutes=%s"); params.append(window_minutes)
    if shift_length_minutes is not None:
        fields.append("shift_length_minutes=%s"); params.append(shift_length_minutes)
    if active is not None:
        fields.append("active=%s"); params.append(active)
    if tap_unit is not None:
        fields.append("tap_unit=%s"); params.append(tap_unit)
    if pieces_per_tap is not None:
        fields.append("pieces_per_tap=%s"); params.append(pieces_per_tap)
    if oee_enabled is not None:
        fields.append("oee_enabled=%s"); params.append(1 if oee_enabled else 0)
    if planning_enabled is not None:
        fields.append("planning_enabled=%s"); params.append(1 if planning_enabled else 0)
    if first_board_5_required is not None:
        fields.append("first_board_5_required=%s"); params.append(1 if first_board_5_required else 0)
    if not fields:
        return
    params.append(line_id)
    with get_cursor() as cur:
        cur.execute(f"UPDATE `lines` SET {', '.join(fields)} WHERE id=%s", params)


def delete_line(line_id):
    with get_cursor() as cur:
        cur.execute("DELETE FROM `lines` WHERE id=%s", (line_id,))


# ---------------------------------------------------------------------------
# OEE hourly defect input
# ---------------------------------------------------------------------------

def get_oee_defect(line_id, hour_start):
    with get_cursor() as cur:
        cur.execute("SELECT * FROM oee_defects WHERE line_id=%s AND hour_start=%s", (line_id, hour_start))
        return cur.fetchone()


def set_oee_defect(line_id, hour_start, defect_qty, entered_by):
    defect_qty = max(0, int(defect_qty or 0))
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO oee_defects (line_id, hour_start, defect_qty, entered_by, created_at, updated_at)
            VALUES (%s, %s, %s, %s, NOW(), NOW())
            ON DUPLICATE KEY UPDATE
                defect_qty=VALUES(defect_qty),
                entered_by=VALUES(entered_by),
                updated_at=NOW()
        """, (line_id, hour_start, defect_qty, entered_by))


def list_oee_defects(line_id, start_at=None, end_at=None):
    q="SELECT * FROM oee_defects WHERE line_id=%s"
    params=[line_id]
    if start_at is not None:
        q += " AND hour_start >= %s"; params.append(start_at)
    if end_at is not None:
        q += " AND hour_start < %s"; params.append(end_at)
    q += " ORDER BY hour_start"
    with get_cursor() as cur:
        cur.execute(q, params)
        return cur.fetchall()


def oee_defect_qty_for_range(line_id, start_at, end_at):
    with get_cursor() as cur:
        cur.execute("""
            SELECT COALESCE(SUM(defect_qty),0) AS qty
            FROM oee_defects
            WHERE line_id=%s AND hour_start >= %s AND hour_start < %s
        """, (line_id, start_at, end_at))
        return int(cur.fetchone()["qty"] or 0)


# ---------------------------------------------------------------------------
# Active lines (per-day activation + confirmed/edited start time)
# ---------------------------------------------------------------------------

def get_active_lines_today(area_id, on_date=None):
    on_date = on_date or date.today()
    with get_cursor() as cur:
        cur.execute("""
            SELECT l.*, a.name AS area_name, al.shift_start_override, al.activated_on
            FROM active_lines al
            JOIN `lines` l ON l.id = al.line_id
            JOIN areas a ON a.id = al.area_id
            WHERE al.area_id=%s AND al.activated_on=%s
            ORDER BY l.name
        """, (area_id, on_date))
        return cur.fetchall()


def list_all_active_lines_today(on_date=None):
    on_date = on_date or date.today()
    with get_cursor() as cur:
        cur.execute("""
            SELECT l.*, a.name AS area_name, al.shift_start_override, al.activated_on
            FROM active_lines al
            JOIN `lines` l ON l.id = al.line_id
            JOIN areas a ON a.id = al.area_id
            WHERE al.activated_on=%s
            ORDER BY a.name, l.name
        """, (on_date,))
        return cur.fetchall()


def get_line_activation(line_id, on_date):
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM active_lines WHERE line_id=%s AND activated_on=%s",
            (line_id, on_date),
        )
        return cur.fetchone()


def set_active_lines_today(area_id, line_ids, activated_by, on_date=None):
    """Diff-based: keeps existing rows (and their start-time overrides) for
    lines that stay active, removes rows for lines being turned off, and adds
    fresh rows (override starts NULL = use the line's default) for newly
    activated lines."""
    on_date = on_date or date.today()
    line_ids = set(line_ids)
    with get_cursor() as cur:
        cur.execute(
            "SELECT line_id FROM active_lines WHERE area_id=%s AND activated_on=%s",
            (area_id, on_date),
        )
        existing = {r["line_id"] for r in cur.fetchall()}
        for lid in existing - line_ids:
            cur.execute(
                "DELETE FROM active_lines WHERE area_id=%s AND line_id=%s AND activated_on=%s",
                (area_id, lid, on_date),
            )
        for lid in line_ids - existing:
            cur.execute(
                "INSERT INTO active_lines (area_id, line_id, activated_on, activated_by) "
                "VALUES (%s, %s, %s, %s)",
                (area_id, lid, on_date, activated_by),
            )


def set_line_start_override(line_id, on_date, start_time):
    with get_cursor() as cur:
        cur.execute(
            "UPDATE active_lines SET shift_start_override=%s WHERE line_id=%s AND activated_on=%s",
            (start_time, line_id, on_date),
        )


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

def list_models():
    """Return active models available for new production configuration."""
    with get_cursor() as cur:
        cur.execute("SELECT * FROM models WHERE COALESCE(is_active, 1)=1 ORDER BY name")
        return cur.fetchall()


def list_archived_models(area_id=None):
    """Return archived models for Admin restore; optionally scope to an Area."""
    with get_cursor() as cur:
        if area_id is None:
            cur.execute("SELECT * FROM models WHERE COALESCE(is_active, 1)=0 ORDER BY name")
        else:
            cur.execute("""
                SELECT DISTINCT m.*
                FROM models m
                JOIN line_models lm ON lm.model_id=m.id
                JOIN `lines` l ON l.id=lm.line_id
                WHERE l.area_id=%s AND COALESCE(m.is_active, 1)=0
                ORDER BY m.name
            """, (area_id,))
        return cur.fetchall()


def restore_model(model_id):
    """Restore an archived model so it can be assigned to lines again."""
    with get_cursor() as cur:
        cur.execute("UPDATE models SET is_active=1 WHERE id=%s", (model_id,))
        return cur.rowcount > 0


def get_model(model_id):
    with get_cursor() as cur:
        cur.execute("SELECT * FROM models WHERE id=%s", (model_id,))
        return cur.fetchone()


def create_model(name, ideal_cycle_time_seconds, count_unit="piece", pieces_per_count=1,
                 mother_model_name=None, solder_paste_thawing_required=False):
    """Create a model and optionally assign it to a shared Base Model group.

    Blank mother_model_name intentionally means the model remains its own
    summary group (its actual model name is used in monthly Defect Summary).
    """
    mother = str(mother_model_name or "").strip() or None
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO models (name, mother_model_name, ideal_cycle_time_seconds, count_unit, pieces_per_count, solder_paste_thawing_required) VALUES (%s, %s, %s, %s, %s, %s)",
            (name, mother, ideal_cycle_time_seconds, count_unit, pieces_per_count,
             1 if solder_paste_thawing_required else 0),
        )
        model_id = int(cur.lastrowid)
        cur.execute(
            "INSERT IGNORE INTO model_first_board_settings (model_id, allowed_minutes) VALUES (%s, 30)",
            (model_id,),
        )
        cur.execute(
            "INSERT IGNORE INTO model_standard_setup_settings (model_id, setup_minutes) VALUES (%s, 30.00)",
            (model_id,),
        )


def update_model(model_id, name=None, ideal_cycle_time_seconds=None, count_unit=None,
                 pieces_per_count=None, mother_model_name=None,
                 solder_paste_thawing_required=None):
    fields, params = [], []
    if name is not None:
        fields.append("name=%s"); params.append(name)
    if ideal_cycle_time_seconds is not None:
        fields.append("ideal_cycle_time_seconds=%s"); params.append(ideal_cycle_time_seconds)
    if count_unit is not None:
        fields.append("count_unit=%s"); params.append(count_unit)
    if pieces_per_count is not None:
        fields.append("pieces_per_count=%s"); params.append(pieces_per_count)
    if mother_model_name is not None:
        # Empty string clears the grouping; blank/null is rendered as actual
        # model name by the Defect Summary monthly views.
        mother = str(mother_model_name or "").strip() or None
        fields.append("mother_model_name=%s"); params.append(mother)
    if solder_paste_thawing_required is not None:
        fields.append("solder_paste_thawing_required=%s")
        params.append(1 if solder_paste_thawing_required else 0)
    if not fields:
        return
    params.append(model_id)
    with get_cursor() as cur:
        cur.execute(f"UPDATE models SET {', '.join(fields)} WHERE id=%s", params)


def get_model_first_board_allowed_minutes(model_id):
    with get_cursor() as cur:
        cur.execute("SELECT allowed_minutes FROM model_first_board_settings WHERE model_id=%s", (int(model_id),))
        row = cur.fetchone()
    return max(0, int(row.get("allowed_minutes") if row else 30))


def set_model_first_board_allowed_minutes(model_id, allowed_minutes):
    minutes = max(0, int(allowed_minutes))
    with get_cursor() as cur:
        cur.execute("""INSERT INTO model_first_board_settings (model_id, allowed_minutes)
                       VALUES (%s,%s)
                       ON DUPLICATE KEY UPDATE allowed_minutes=VALUES(allowed_minutes)""",
                    (int(model_id), minutes))
    return minutes


def get_model_standard_setup_minutes(model_id):
    """Return a model's standard setup allowance in minutes (default 30)."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT setup_minutes FROM model_standard_setup_settings WHERE model_id=%s",
            (int(model_id),),
        )
        row = cur.fetchone()
    return max(0.0, round(float(row.get("setup_minutes") if row else 30.0), 2))


def set_model_standard_setup_minutes(model_id, setup_minutes):
    """Save the standard setup allowance used by Performance calculations."""
    minutes = max(0.0, round(float(setup_minutes or 0), 2))
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO model_standard_setup_settings (model_id, setup_minutes)
               VALUES (%s,%s)
               ON DUPLICATE KEY UPDATE setup_minutes=VALUES(setup_minutes)""",
            (int(model_id), minutes),
        )
    return minutes


def _base_model_transition_key(from_base_model, to_base_model):
    """Stable key for a Base Model transition without a wide UTF-8 composite index."""
    source = str(from_base_model or "").strip()
    target = str(to_base_model or "").strip()
    return hashlib.sha256((source + "\x1f" + target).encode("utf-8")).hexdigest()


def list_base_model_names():
    with get_cursor() as cur:
        cur.execute("""SELECT DISTINCT COALESCE(NULLIF(TRIM(mother_model_name),''), name) AS base_model_name
                       FROM models WHERE COALESCE(is_active,1)=1
                       ORDER BY base_model_name""")
        return [str(row["base_model_name"]) for row in cur.fetchall() if row.get("base_model_name")]


def get_base_model_changeover_matrix(base_models=None):
    base_models = list(base_models if base_models is not None else list_base_model_names())
    result = {source: {target: 30 for target in base_models} for source in base_models}
    if not base_models:
        return result
    with get_cursor() as cur:
        cur.execute("SELECT from_base_model, to_base_model, allowed_minutes FROM base_model_changeover_settings")
        for row in cur.fetchall():
            source, target = row.get("from_base_model"), row.get("to_base_model")
            if source in result and target in result[source]:
                result[source][target] = max(0, int(row.get("allowed_minutes") or 0))
    return result


def set_base_model_changeover_matrix(matrix):
    with get_cursor() as cur:
        for source, targets in (matrix or {}).items():
            source = str(source or "").strip()
            if not source:
                continue
            for target, minutes in (targets or {}).items():
                target = str(target or "").strip()
                if not target:
                    continue
                value = max(0, int(minutes or 0))
                pair_key = _base_model_transition_key(source, target)
                cur.execute("""INSERT INTO base_model_changeover_settings
                               (pair_key, from_base_model, to_base_model, allowed_minutes)
                               VALUES (%s,%s,%s,%s)
                               ON DUPLICATE KEY UPDATE
                                   from_base_model=VALUES(from_base_model),
                                   to_base_model=VALUES(to_base_model),
                                   allowed_minutes=VALUES(allowed_minutes)""",
                            (pair_key, source, target, value))
    return True


def get_base_model_changeover_allowed_minutes(from_base_model, to_base_model):
    if not from_base_model or not to_base_model:
        return 30
    pair_key = _base_model_transition_key(from_base_model, to_base_model)
    with get_cursor() as cur:
        cur.execute("""SELECT allowed_minutes FROM base_model_changeover_settings
                       WHERE pair_key=%s""", (pair_key,))
        row = cur.fetchone()
    return max(0, int(row.get("allowed_minutes") if row else 30))


def _system_machine_id_for_line(cur, line_id):
    cur.execute("""SELECT id FROM machines
                   WHERE line_id=%s AND is_system_generated=1 LIMIT 1 FOR UPDATE""", (int(line_id),))
    row = cur.fetchone()
    if row:
        return int(row["id"])
    cur.execute("""INSERT INTO machines (line_id, name, is_system_generated)
                   VALUES (%s, 'SYSTEM - LINE PROCESS', 1)""", (int(line_id),))
    return int(cur.lastrowid)


def _create_system_downtime_event(cur, *, line_id, reported_by, start_at, stop_at,
                                  details, operator_remarks, auto_source, auto_source_id):
    """Insert one closed, raw Andon downtime event for a setup-time overrun."""
    if not start_at or not stop_at or stop_at <= start_at:
        return None
    if not reported_by:
        raise ValueError("A user ID is required to audit the system-generated downtime trigger.")
    machine_id = _system_machine_id_for_line(cur, line_id)
    cur.execute("SELECT area_id FROM `lines` WHERE id=%s", (int(line_id),))
    line_row = cur.fetchone()
    if not line_row:
        raise ValueError("Line not found while creating automatic downtime.")
    # Avoid INSERT IGNORE: it can silently suppress constraint/data errors,
    # leaving a completed First Board confirmation without its Andon event.
    # The unique auto_source/auto_source_id key still makes retries idempotent.
    cur.execute("""INSERT INTO downtime_events
                   (area_id, line_id, machine_id, stage, reported_by, reported_at,
                    start_at, stop_at, downtime_details, action_taken, operator_remarks,
                    include_in_official, system_generated, auto_source, auto_source_id)
                   VALUES (%s,%s,%s,'raw_closed',%s,%s,%s,%s,%s,%s,%s,0,1,%s,%s)
                   ON DUPLICATE KEY UPDATE id=LAST_INSERT_ID(id)""",
                (int(line_row["area_id"]), int(line_id), machine_id, int(reported_by),
                 start_at, start_at, stop_at, str(details),
                 "Please see above operator remarks", operator_remarks or None,
                 str(auto_source), int(auto_source_id)))
    event_id = int(cur.lastrowid or 0)
    if not event_id:
        cur.execute("SELECT id FROM downtime_events WHERE auto_source=%s AND auto_source_id=%s",
                    (str(auto_source), int(auto_source_id)))
        existing = cur.fetchone()
        event_id = int(existing["id"]) if existing else 0
    return event_id or None


def ensure_first_board_downtime_events_for_report(area_id=None, start_at=None, end_at=None):
    """Backfill confirmed First Board overruns missing from earlier app builds.

    The operation derives the overrun from the persisted confirmation audit,
    writes one raw Andon record per plan, and never creates Official Register rows.
    """
    if not start_at or not end_at or end_at <= start_at:
        return 0
    created = 0
    with get_conn() as conn:
        try:
            conn.begin()
            with conn.cursor() as cur:
                sql = """SELECT pp.id AS plan_id, pp.line_id, pp.first_board_5_started_at,
                                pp.first_board_5_confirmed_at, pp.first_board_5_confirmed_by,
                                pp.first_board_5_remarks, COALESCE(s.allowed_minutes,30) AS allowed_minutes
                         FROM production_plans pp
                         JOIN `lines` l ON l.id=pp.line_id
                         LEFT JOIN model_first_board_settings s ON s.model_id=pp.model_id
                         WHERE pp.first_board_5_result='ok'
                           AND pp.first_board_5_started_at IS NOT NULL
                           AND pp.first_board_5_confirmed_at IS NOT NULL
                           AND COALESCE(pp.first_board_downtime_handled,0)=0
                           AND pp.first_board_5_started_at < %s
                           AND pp.first_board_5_confirmed_at > %s"""
                params = [end_at, start_at]
                if area_id:
                    sql += " AND l.area_id=%s"
                    params.append(int(area_id))
                sql += " ORDER BY pp.first_board_5_started_at FOR UPDATE"
                cur.execute(sql, params)
                plans = cur.fetchall()
                for plan in plans:
                    started_at = plan.get("first_board_5_started_at")
                    confirmed_at = plan.get("first_board_5_confirmed_at")
                    if not started_at or not confirmed_at:
                        continue
                    allowed = max(0, int(plan.get("allowed_minutes") or 0))
                    overrun_start = started_at + timedelta(minutes=allowed)
                    if confirmed_at <= overrun_start:
                        cur.execute("UPDATE production_plans SET first_board_downtime_handled=1 WHERE id=%s", (int(plan["plan_id"]),))
                        continue
                    cur.execute("""SELECT id FROM downtime_events
                                   WHERE auto_source='first_board' AND auto_source_id=%s
                                   LIMIT 1 FOR UPDATE""", (int(plan["plan_id"]),))
                    if cur.fetchone():
                        cur.execute("UPDATE production_plans SET first_board_downtime_handled=1 WHERE id=%s", (int(plan["plan_id"]),))
                        continue
                    if not plan.get("first_board_5_confirmed_by"):
                        cur.execute("UPDATE production_plans SET first_board_downtime_handled=1 WHERE id=%s", (int(plan["plan_id"]),))
                        continue
                    event_id = _create_system_downtime_event(
                        cur, line_id=plan["line_id"],
                        reported_by=plan["first_board_5_confirmed_by"],
                        start_at=overrun_start, stop_at=confirmed_at,
                        details="First Board Confirmation",
                        operator_remarks=plan.get("first_board_5_remarks"),
                        auto_source="first_board", auto_source_id=int(plan["plan_id"]),
                    )
                    if event_id:
                        created += 1
                        cur.execute("UPDATE production_plans SET first_board_downtime_handled=1 WHERE id=%s", (int(plan["plan_id"]),))
            conn.commit()
            return created
        except Exception:
            conn.rollback()
            raise


def system_generated_setup_downtime_seconds(line_id, start_at, end_at):
    if end_at <= start_at:
        return 0
    with get_cursor() as cur:
        cur.execute("""SELECT reported_at, stop_at FROM downtime_events
                       WHERE line_id=%s AND system_generated=1
                         AND auto_source IN ('first_board','changeover')
                         AND reported_at < %s AND stop_at > %s""",
                    (int(line_id), end_at, start_at))
        rows = cur.fetchall()
    intervals = []
    for row in rows:
        a = max(start_at, row.get("reported_at")) if row.get("reported_at") else None
        b = min(end_at, row.get("stop_at")) if row.get("stop_at") else None
        if a and b and b > a:
            intervals.append((a,b))
    if not intervals:
        return 0
    intervals.sort(key=lambda x:x[0])
    total=0.0; a,b=intervals[0]
    for na,nb in intervals[1:]:
        if na <= b:
            if nb>b: b=nb
        else:
            total += (b-a).total_seconds(); a,b=na,nb
    total += (b-a).total_seconds()
    return int(total)


def get_model_plan_capacity_profile(model_id):
    """Return saved six-period PCS capacities, or None when not customized."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT period_1_pcs, period_2_pcs, period_3_pcs,
                      period_4_pcs, period_5_pcs, period_6_pcs
               FROM model_plan_capacity_settings WHERE model_id=%s""",
            (model_id,),
        )
        row = cur.fetchone()
    if not row:
        return None
    return [max(0, int(row.get(f"period_{i}_pcs") or 0)) for i in range(1, 7)]


def set_model_plan_capacity_profile(model_id, capacities):
    """Save six sequential model capacity targets in PCS."""
    if len(capacities) != 6:
        raise ValueError("Exactly six two-hour capacity values are required.")
    values = [int(v) for v in capacities]
    if any(v < 0 for v in values):
        raise ValueError("Capacity values cannot be negative.")
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO model_plan_capacity_settings
               (model_id, period_1_pcs, period_2_pcs, period_3_pcs,
                period_4_pcs, period_5_pcs, period_6_pcs)
               VALUES (%s,%s,%s,%s,%s,%s,%s)
               ON DUPLICATE KEY UPDATE
                period_1_pcs=VALUES(period_1_pcs),
                period_2_pcs=VALUES(period_2_pcs),
                period_3_pcs=VALUES(period_3_pcs),
                period_4_pcs=VALUES(period_4_pcs),
                period_5_pcs=VALUES(period_5_pcs),
                period_6_pcs=VALUES(period_6_pcs)""",
            (model_id, *values),
        )


def get_model_plan_availability_profile(model_id):
    """Return six per-model planned-downtime allowances in minutes.

    A model without customized values uses zero planned downtime in all six
    periods; the caller still uses the standard 120/160-minute period lengths.
    """
    with get_cursor() as cur:
        cur.execute(
            """SELECT period_1_minutes, period_2_minutes, period_3_minutes,
                      period_4_minutes, period_5_minutes, period_6_minutes
               FROM model_plan_availability_settings WHERE model_id=%s""",
            (model_id,),
        )
        row = cur.fetchone()
    if not row:
        return [0] * 6
    return [max(0.0, round(float(row.get(f"period_{i}_minutes") or 0), 2)) for i in range(1, 7)]


def set_model_plan_availability_profile(model_id, allowances):
    """Save six per-model planned-downtime allowances in minutes."""
    if len(allowances) != 6:
        raise ValueError("Exactly six planned-downtime values are required.")
    try:
        values = [Decimal(str(v)).quantize(Decimal("0.01")) for v in allowances]
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("Planned downtime values must be valid numbers.")
    limits = [Decimal("120.00"), Decimal("120.00"), Decimal("120.00"),
              Decimal("120.00"), Decimal("120.00"), Decimal("160.00")]
    if any(v < 0 or v > limits[i] for i, v in enumerate(values)):
        raise ValueError("Planned downtime must be between zero and the period duration.")
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO model_plan_availability_settings
               (model_id, period_1_minutes, period_2_minutes, period_3_minutes,
                period_4_minutes, period_5_minutes, period_6_minutes)
               VALUES (%s,%s,%s,%s,%s,%s,%s)
               ON DUPLICATE KEY UPDATE
                period_1_minutes=VALUES(period_1_minutes),
                period_2_minutes=VALUES(period_2_minutes),
                period_3_minutes=VALUES(period_3_minutes),
                period_4_minutes=VALUES(period_4_minutes),
                period_5_minutes=VALUES(period_5_minutes),
                period_6_minutes=VALUES(period_6_minutes)""",
            (model_id, *values),
        )


def delete_model(model_id):
    """Safely remove an unused model or archive one with historical references.

    Production plans, model-change history, and defect transactions are
    retained. If any of those records refer to the model, it is soft-archived
    so historical joins/graphs continue to work and the model is removed from
    new production selectors. Only models with no such history are deleted.
    """
    model_id = int(model_id)
    historical_tables = ("production_plans", "line_model_log", "defect_logs")
    with get_cursor() as cur:
        cur.execute("SELECT id, is_active FROM models WHERE id=%s", (model_id,))
        model_row = cur.fetchone()
        if not model_row:
            return {"action": "not_found", "model_id": model_id, "references": {}}

        references = {}
        for table in historical_tables:
            # These table names are fixed constants controlled by this code.
            cur.execute(f"SELECT COUNT(*) AS total FROM `{table}` WHERE model_id=%s", (model_id,))
            count_row = cur.fetchone() or {}
            count = int(count_row.get("total") or 0)
            if count:
                references[table] = count

        if references:
            cur.execute("UPDATE models SET is_active=0 WHERE id=%s", (model_id,))
            return {"action": "archived", "model_id": model_id, "references": references}

        # No production/defect history references this model. Remaining
        # configuration rows (line assignments, capacity profile and unused
        # defect catalog entries) are safely removed by their existing CASCADE
        # foreign keys. A concurrently-created reference is still protected
        # by the database FK and will raise rather than lose history.
        cur.execute("DELETE FROM models WHERE id=%s", (model_id,))
        return {"action": "deleted", "model_id": model_id, "references": {}}


# ---------------------------------------------------------------------------
# Model-scoped helpers / defect catalog + defect logs
# ---------------------------------------------------------------------------

def list_models_for_area(area_id, include_archived=False):
    """Models assigned to an Area; archived models are optional for history views."""
    active_clause = "" if include_archived else " AND COALESCE(m.is_active, 1)=1"
    with get_cursor() as cur:
        cur.execute(f"""
            SELECT DISTINCT m.*
            FROM models m
            JOIN line_models lm ON lm.model_id=m.id
            JOIN `lines` l ON l.id=lm.line_id
            WHERE l.area_id=%s{active_clause}
            ORDER BY m.name
        """, (area_id,))
        return cur.fetchall()


def set_lines_for_model_in_area(model_id, area_id, line_ids):
    """Replace only the model's line assignments inside one Area.

    This protects other Areas when an area-limited Admin edits a model whose
    same model is also used elsewhere.
    """
    wanted = {int(x) for x in line_ids}
    with get_cursor() as cur:
        cur.execute("SELECT id FROM `lines` WHERE area_id=%s", (area_id,))
        area_line_ids = {int(r["id"]) for r in cur.fetchall()}
        invalid = wanted - area_line_ids
        if invalid:
            raise ValueError("One or more selected lines are outside the assigned Area.")
        cur.execute("""
            SELECT lm.line_id
            FROM line_models lm
            JOIN `lines` l ON l.id=lm.line_id
            WHERE lm.model_id=%s AND l.area_id=%s
        """, (model_id, area_id))
        existing = {int(r["line_id"]) for r in cur.fetchall()}
        for lid in existing - wanted:
            cur.execute("DELETE FROM line_models WHERE model_id=%s AND line_id=%s", (model_id, lid))
        for lid in wanted - existing:
            cur.execute("INSERT INTO line_models (line_id, model_id) VALUES (%s, %s)", (lid, model_id))


def create_defect_code(model_id, defect_code, description=None, created_by=None):
    code = str(defect_code or "").strip()
    desc = str(description or "").strip() or None
    if not code:
        raise ValueError("Defect code is required.")
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO defect_codes (model_id, defect_code, description, created_by, created_at)
            VALUES (%s,%s,%s,%s,%s)
        """, (model_id, code, desc, created_by, datetime.now()))
        return cur.lastrowid


def list_defect_codes(model_id, active_only=True):
    with get_cursor() as cur:
        cur.execute("""
            SELECT dc.*, m.name AS model_name
            FROM defect_codes dc
            JOIN models m ON m.id=dc.model_id
            WHERE dc.model_id=%s
            ORDER BY dc.defect_code, dc.id
        """, (model_id,))
        return cur.fetchall()


def delete_defect_code(defect_code_id):
    """Delete the catalog item only. Historical defect logs remain because
    defect_logs snapshots the code/description and its FK is SET NULL."""
    with get_cursor() as cur:
        cur.execute("DELETE FROM defect_codes WHERE id=%s", (defect_code_id,))
        return cur.rowcount > 0


def copy_defect_codes(source_model_id, target_model_id, created_by=None):
    """Copy all source-model codes/descriptions to the target model.

    Existing target codes are kept unchanged; the return value reports how
    many were added and how many were skipped as duplicates.
    """
    if int(source_model_id) == int(target_model_id):
        raise ValueError("Source and target models must be different.")
    with get_cursor() as cur:
        cur.execute("SELECT defect_code, description FROM defect_codes WHERE model_id=%s ORDER BY id", (source_model_id,))
        source_rows = cur.fetchall()
        added = 0; skipped = 0; now = datetime.now()
        for r in source_rows:
            cur.execute("SELECT 1 FROM defect_codes WHERE model_id=%s AND defect_code=%s LIMIT 1", (target_model_id, r["defect_code"]))
            if cur.fetchone():
                skipped += 1
                continue
            cur.execute("""
                INSERT INTO defect_codes (model_id, defect_code, description, created_by, created_at)
                VALUES (%s,%s,%s,%s,%s)
            """, (target_model_id, r["defect_code"], r["description"], created_by, now))
            added += 1
        return {"added": added, "skipped": skipped, "source_count": len(source_rows)}


def log_defect(area_id, line_id, model_id, defect_code_id, quantity, entered_by,
               notes=None, plan_id=None, created_at=None):
    quantity = int(quantity)
    if quantity <= 0:
        raise ValueError("Defect quantity must be at least 1.")
    with get_cursor() as cur:
        cur.execute("""
            SELECT dc.defect_code, dc.description
            FROM defect_codes dc
            WHERE dc.id=%s AND dc.model_id=%s
        """, (defect_code_id, model_id))
        code_row = cur.fetchone()
        if not code_row:
            raise ValueError("Selected defect code is not configured for this model.")
        cur.execute("SELECT id FROM `lines` WHERE id=%s AND area_id=%s", (line_id, area_id))
        if not cur.fetchone():
            raise ValueError("Selected line does not belong to the selected Area.")
        if plan_id is not None:
            cur.execute("SELECT id, model_id, line_id FROM production_plans WHERE id=%s", (plan_id,))
            plan = cur.fetchone()
            if not plan or int(plan["model_id"]) != int(model_id) or int(plan["line_id"]) != int(line_id):
                raise ValueError("Selected production plan does not match the line/model.")
        now = created_at or datetime.now()
        cur.execute("""
            INSERT INTO defect_logs
                (area_id,line_id,plan_id,model_id,defect_code_id,defect_code,description,quantity,logged_by,notes,created_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (area_id,line_id,plan_id,model_id,defect_code_id,code_row["defect_code"],code_row["description"],quantity,entered_by,notes,now))
        return cur.lastrowid


def delete_defect_log(defect_log_id):
    with get_cursor() as cur:
        cur.execute("DELETE FROM defect_logs WHERE id=%s", (defect_log_id,))
        return cur.rowcount > 0


def defect_qty_for_plan_and_model(plan_id, model_id=None):
    """Return defect quantity from the model-specific Defect Summary logs for one production plan."""
    with get_cursor() as cur:
        sql = "SELECT COALESCE(SUM(quantity),0) AS qty FROM defect_logs WHERE plan_id=%s"
        params = [plan_id]
        if model_id is not None:
            sql += " AND model_id=%s"
            params.append(model_id)
        cur.execute(sql, params)
        row = cur.fetchone() or {}
        return int(row.get("qty") or 0)


def defect_qty_for_line_model_periods(line_id, model_id, periods):
    """Return defects for a model's running periods, retaining late inspection NGs.

    Plan-linked defect logs belong to the production plan/model, not necessarily
    the timestamp when inspection finally entered the NG. When a complete plan
    falls inside the requested reporting period (e.g. a daily OEE summary), count
    every defect linked to that plan even if inspection was completed after the
    machine stopped. For smaller/partial windows, retain the original timestamp
    behavior, but only for plan records whose production interval overlaps that
    window. Legacy defect logs without a plan_id remain timestamp-scoped.
    """
    total = 0
    with get_cursor() as cur:
        for start_at, end_at in periods or []:
            if not start_at or not end_at or end_at <= start_at:
                continue
            cur.execute("""
                SELECT COALESCE(SUM(d.quantity),0) AS qty
                FROM defect_logs d
                LEFT JOIN production_plans pp ON pp.id=d.plan_id
                WHERE d.line_id=%s AND d.model_id=%s
                  AND (
                    (d.plan_id IS NULL AND d.created_at >= %s AND d.created_at < %s)
                    OR (
                      d.plan_id IS NOT NULL
                      AND pp.line_id=%s AND pp.model_id=%s
                      AND (
                        (
                          pp.started_at >= %s AND pp.started_at < %s
                          AND COALESCE(pp.completed_at,%s) <= %s
                        )
                        OR (
                          d.created_at >= %s AND d.created_at < %s
                          AND pp.started_at < %s
                          AND COALESCE(pp.completed_at,%s) > %s
                        )
                      )
                    )
                  )
            """, (
                line_id, model_id,
                start_at, end_at,
                line_id, model_id,
                start_at, end_at, end_at, end_at,
                start_at, end_at, end_at, end_at, start_at,
            ))
            row = cur.fetchone() or {}
            total += int(row.get("qty") or 0)
    return total


def list_defect_logs_for_line_model_periods(line_id, model_id, periods):
    """Return the exact defect rows included by defect_qty_for_line_model_periods().

    This is an audit companion for OEE Calculation Breakdown. Keep its period
    and late-inspection attribution rules aligned with the quantity function.
    """
    rows = []
    with get_cursor() as cur:
        for start_at, end_at in periods or []:
            if not start_at or not end_at or end_at <= start_at:
                continue
            cur.execute("""
                SELECT d.id, d.line_id, d.model_id, d.plan_id, d.defect_code,
                       d.description, d.quantity, d.notes, d.created_at,
                       u.full_name AS logged_by_name
                FROM defect_logs d
                LEFT JOIN production_plans pp ON pp.id=d.plan_id
                LEFT JOIN users u ON u.id=d.logged_by
                WHERE d.line_id=%s AND d.model_id=%s
                  AND (
                    (d.plan_id IS NULL AND d.created_at >= %s AND d.created_at < %s)
                    OR (
                      d.plan_id IS NOT NULL
                      AND pp.line_id=%s AND pp.model_id=%s
                      AND (
                        (
                          pp.started_at >= %s AND pp.started_at < %s
                          AND COALESCE(pp.completed_at,%s) <= %s
                        )
                        OR (
                          d.created_at >= %s AND d.created_at < %s
                          AND pp.started_at < %s
                          AND COALESCE(pp.completed_at,%s) > %s
                        )
                      )
                    )
                  )
                ORDER BY d.created_at, d.id
            """, (
                line_id, model_id,
                start_at, end_at,
                line_id, model_id,
                start_at, end_at, end_at, end_at,
                start_at, end_at, end_at, end_at, start_at,
            ))
            rows.extend(cur.fetchall())
    return rows


def defects_for_plan_and_model(plan_id, model_id=None):
    sql = """
        SELECT d.*, u.full_name AS logged_by_name
        FROM defect_logs d
        LEFT JOIN users u ON u.id=d.logged_by
        WHERE d.plan_id=%s
    """
    params=[plan_id]
    if model_id is not None:
        sql += " AND d.model_id=%s"; params.append(model_id)
    sql += " ORDER BY d.created_at DESC, d.id DESC"
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def defect_summary_for_plan_and_model(plan_id, model_id=None):
    sql = """
        SELECT d.defect_code, d.description,
               COALESCE(SUM(d.quantity),0) AS total_qty, COUNT(*) AS entries
        FROM defect_logs d
        WHERE d.plan_id=%s
    """
    params=[plan_id]
    if model_id is not None:
        sql += " AND d.model_id=%s"; params.append(model_id)
    sql += " GROUP BY d.defect_code, d.description ORDER BY total_qty DESC, d.defect_code"
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def defect_model_group_name(model):
    """Return a model's monthly defect-summary group label.

    If a Base Model is configured, use it; otherwise preserve the actual
    model name as its own group.
    """
    if not model:
        return ""
    return str(model.get("mother_model_name") or "").strip() or str(model.get("name") or "")


def defect_totals_by_day_and_model(area_id, start_at, end_at, line_id=None):
    """Daily defect quantities consolidated by Base Model, falling back to
    actual model name when the model has no mother_model_name assigned."""
    group_expr = "COALESCE(NULLIF(TRIM(m.mother_model_name), ''), m.name)"
    sql = f"""
        SELECT DATE(d.created_at) AS day, {group_expr} AS model_name,
               COALESCE(SUM(d.quantity),0) AS total_qty
        FROM defect_logs d
        JOIN models m ON m.id=d.model_id
        WHERE d.area_id=%s AND d.created_at >= %s AND d.created_at < %s
    """
    params=[area_id,start_at,end_at]
    if line_id is not None:
        sql += " AND d.line_id=%s"; params.append(line_id)
    sql += f" GROUP BY DATE(d.created_at), {group_expr} ORDER BY day, model_name"
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def defect_totals_by_day_and_group_code(area_id, model_group_name, start_at, end_at, line_id=None):
    """Daily defect-code totals across all actual models in one Base Model group.

    Quantities are grouped by NG/defect code only, so the same code from
    multiple actual models contributes to one chart series.
    """
    group_expr = "COALESCE(NULLIF(TRIM(m.mother_model_name), ''), m.name)"
    sql = f"""
        SELECT DATE(d.created_at) AS day, d.defect_code,
               MAX(COALESCE(d.description, '')) AS description,
               COALESCE(SUM(d.quantity),0) AS total_qty
        FROM defect_logs d
        JOIN models m ON m.id=d.model_id
        WHERE d.area_id=%s AND d.created_at >= %s AND d.created_at < %s
          AND {group_expr}=%s
    """
    params=[area_id,start_at,end_at,model_group_name]
    if line_id is not None:
        sql += " AND d.line_id=%s"; params.append(line_id)
    sql += " GROUP BY DATE(d.created_at), d.defect_code ORDER BY day, d.defect_code"
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def defect_totals_by_day_and_actual_model(area_id, start_at, end_at, line_id=None):
    """Daily defect quantities grouped by actual model name (not Base Model)."""
    sql = """
        SELECT DATE(d.created_at) AS day, m.id AS model_id, m.name AS model_name,
               COALESCE(SUM(d.quantity),0) AS total_qty
        FROM defect_logs d
        JOIN models m ON m.id=d.model_id
        WHERE d.area_id=%s AND d.created_at >= %s AND d.created_at < %s
    """
    params=[area_id,start_at,end_at]
    if line_id is not None:
        sql += " AND d.line_id=%s"; params.append(line_id)
    sql += " GROUP BY DATE(d.created_at), m.id, m.name ORDER BY day, model_name"
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def defect_totals_by_day_and_actual_model_code(area_id, model_id, start_at, end_at, line_id=None):
    """Daily defect-code totals for one actual model, grouped by NG code only."""
    sql = """
        SELECT DATE(d.created_at) AS day, d.defect_code,
               MAX(COALESCE(d.description, '')) AS description,
               COALESCE(SUM(d.quantity),0) AS total_qty
        FROM defect_logs d
        WHERE d.area_id=%s AND d.model_id=%s AND d.created_at >= %s AND d.created_at < %s
    """
    params=[area_id,model_id,start_at,end_at]
    if line_id is not None:
        sql += " AND d.line_id=%s"; params.append(line_id)
    sql += " GROUP BY DATE(d.created_at), d.defect_code ORDER BY day, d.defect_code"
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def defect_totals_by_day_and_code(area_id, model_id, start_at, end_at, line_id=None):
    sql = """
        SELECT DATE(d.created_at) AS day, d.defect_code, d.description,
               COALESCE(SUM(d.quantity),0) AS total_qty
        FROM defect_logs d
        WHERE d.area_id=%s AND d.model_id=%s AND d.created_at >= %s AND d.created_at < %s
    """
    params=[area_id,model_id,start_at,end_at]
    if line_id is not None:
        sql += " AND d.line_id=%s"; params.append(line_id)
    sql += " GROUP BY DATE(d.created_at), d.defect_code, d.description ORDER BY day, d.defect_code"
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def defect_totals_by_code(area_id, start_at, end_at, line_id=None, model_id=None):
    sql = """
        SELECT d.model_id, m.name AS model_name, d.defect_code, d.description,
               COALESCE(SUM(d.quantity),0) AS total_qty
        FROM defect_logs d
        JOIN models m ON m.id=d.model_id
        WHERE d.area_id=%s AND d.created_at >= %s AND d.created_at < %s
    """
    params=[area_id,start_at,end_at]
    if line_id is not None:
        sql += " AND d.line_id=%s"; params.append(line_id)
    if model_id is not None:
        sql += " AND d.model_id=%s"; params.append(model_id)
    sql += " GROUP BY d.model_id, m.name, d.defect_code, d.description ORDER BY total_qty DESC, m.name, d.defect_code"
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


# ---------------------------------------------------------------------------
# Line <-> allowed models (which models a given line is permitted to run)
# ---------------------------------------------------------------------------

def list_models_for_line(line_id, include_archived=False):
    """Models allowed on this line; archived models can be included in history views."""
    active_clause = "" if include_archived else " AND COALESCE(m.is_active, 1)=1"
    with get_cursor() as cur:
        cur.execute(f"""
            SELECT m.* FROM line_models lm
            JOIN models m ON m.id = lm.model_id
            WHERE lm.line_id=%s{active_clause}
            ORDER BY m.name
        """, (line_id,))
        return cur.fetchall()


def list_lines_for_model(model_id):
    """Lines a given model is allowed to run on."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT l.*, a.name AS area_name FROM line_models lm
            JOIN `lines` l ON l.id = lm.line_id
            JOIN areas a ON a.id = l.area_id
            WHERE lm.model_id=%s
            ORDER BY a.name, l.name
        """, (model_id,))
        return cur.fetchall()


def set_lines_for_model(model_id, line_ids):
    """Diff-based: replace the full set of lines a model is allowed on."""
    line_ids = set(line_ids)
    with get_cursor() as cur:
        cur.execute("SELECT line_id FROM line_models WHERE model_id=%s", (model_id,))
        existing = {r["line_id"] for r in cur.fetchall()}
        for lid in existing - line_ids:
            cur.execute("DELETE FROM line_models WHERE model_id=%s AND line_id=%s",
                        (model_id, lid))
        for lid in line_ids - existing:
            cur.execute("INSERT INTO line_models (line_id, model_id) VALUES (%s, %s)",
                        (lid, model_id))


def set_models_for_line(line_id, model_ids):
    """Diff-based: replace the full set of models allowed on a line."""
    model_ids = set(model_ids)
    with get_cursor() as cur:
        cur.execute("SELECT model_id FROM line_models WHERE line_id=%s", (line_id,))
        existing = {r["model_id"] for r in cur.fetchall()}
        for mid in existing - model_ids:
            cur.execute("DELETE FROM line_models WHERE line_id=%s AND model_id=%s",
                        (line_id, mid))
        for mid in model_ids - existing:
            cur.execute("INSERT INTO line_models (line_id, model_id) VALUES (%s, %s)",
                        (line_id, mid))


# ---------------------------------------------------------------------------
# Line <-> current model assignment
# ---------------------------------------------------------------------------

def get_model_log(line_id, upto_dt=None):
    upto_dt = upto_dt or datetime.now()
    with get_cursor() as cur:
        cur.execute("""
            SELECT lml.*, m.name AS model_name, m.ideal_cycle_time_seconds,
                   m.count_unit, m.pieces_per_count
            FROM line_model_log lml
            JOIN models m ON m.id = lml.model_id
            WHERE lml.line_id=%s AND lml.set_at <= %s
            ORDER BY lml.set_at
        """, (line_id, upto_dt))
        return cur.fetchall()


def recent_model_log(line_id, limit=20):
    with get_cursor() as cur:
        cur.execute("""
            SELECT lml.*, m.name AS model_name, u.full_name AS set_by_name
            FROM line_model_log lml
            JOIN models m ON m.id = lml.model_id
            LEFT JOIN users u ON u.id = lml.set_by
            WHERE lml.line_id=%s
            ORDER BY lml.set_at DESC
            LIMIT %s
        """, (line_id, limit))
        return cur.fetchall()


def current_model(line_id, at_dt=None):
    """Return the model that is authoritative for the current running plan.

    A line may have a historical model-log entry from the previous plan.
    While a production plan is active, Leader Setup's selected plan model
    must always win so its count conversion (PCS/count) and ideal cycle time
    cannot be inherited from the previous model.
    """
    at_dt = at_dt or datetime.now()
    try:
        plan = active_plan_for_shift(line_id, shift_start=production_shift_start())
        if plan and plan.get("started_at") and plan["started_at"] <= at_dt:
            return {
                "model_id": plan["model_id"],
                "model_name": plan["model_name"],
                "ideal_cycle_time_seconds": plan["ideal_cycle_time_seconds"],
                "count_unit": plan.get("count_unit") or "piece",
                "pieces_per_count": int(plan.get("pieces_per_count") or 1),
                "line_id": line_id,
                "set_at": plan["started_at"],
            }
    except Exception:
        # Fall back to the historical model log if the plan lookup is unavailable.
        pass
    log = get_model_log(line_id, at_dt)
    return log[-1] if log else None


def set_current_model(line_id, model_id, set_by, note=None, set_at=None):
    """Also auto-stops the line's production status at the same instant — a
    model change means a changeover, so the previous 'running' clock should
    not silently keep counting against the new model. The operator/leader
    must explicitly hit Start on the Line Board once the changeover is
    physically done."""
    set_at = set_at or datetime.now()
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO line_model_log (line_id, model_id, set_at, set_by, note) "
            "VALUES (%s, %s, %s, %s, %s)",
            (line_id, model_id, set_at, set_by, note),
        )
        cur.execute(
            "INSERT INTO line_status_log (line_id, status, changed_at, changed_by, note) "
            "VALUES (%s, 'stopped', %s, %s, %s)",
            (line_id, set_at, set_by, "auto-stopped: model changed"),
        )


# ---------------------------------------------------------------------------
# Line running/paused/stopped status
# ---------------------------------------------------------------------------

def get_status_log(line_id, upto_dt=None):
    upto_dt = upto_dt or datetime.now()
    with get_cursor() as cur:
        cur.execute("""
            SELECT * FROM line_status_log
            WHERE line_id=%s AND changed_at <= %s
            ORDER BY changed_at
        """, (line_id, upto_dt))
        return cur.fetchall()


def current_line_status(line_id, at_dt=None):
    """A plan must be explicitly started. New planning-board lines therefore
    wait in stopped state until the operator presses Start production."""
    log = get_status_log(line_id, at_dt)
    return log[-1]["status"] if log else "stopped"


def set_line_status(line_id, status, changed_by, note=None, changed_at=None):
    changed_at = changed_at or datetime.now()
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO line_status_log (line_id, status, changed_at, changed_by, note) "
            "VALUES (%s, %s, %s, %s, %s)",
            (line_id, status, changed_at, changed_by, note),
        )


def recent_status_log(line_id, limit=20):
    with get_cursor() as cur:
        cur.execute("""
            SELECT lsl.*, u.full_name AS changed_by_name
            FROM line_status_log lsl
            LEFT JOIN users u ON u.id = lsl.changed_by
            WHERE lsl.line_id=%s
            ORDER BY lsl.changed_at DESC
            LIMIT %s
        """, (line_id, limit))
        return cur.fetchall()


# ---------------------------------------------------------------------------
# Production planning queue + changeover timeline
# ---------------------------------------------------------------------------

PRODUCTION_SHIFT_START_HOUR = 7

def production_shift_start(at_dt=None):
    """Return the production shift boundary for the 7:00 AM daily shift.

    The production day runs from 07:00 through 06:59:59 of the following
    calendar day.  This keeps planning queues isolated by production shift
    without deleting historical plans from the database.
    """
    at_dt = at_dt or datetime.now()
    boundary = at_dt.replace(hour=PRODUCTION_SHIFT_START_HOUR, minute=0, second=0, microsecond=0)
    if at_dt < boundary:
        boundary -= timedelta(days=1)
    return boundary

def production_shift_end(at_dt=None):
    return production_shift_start(at_dt) + timedelta(days=1)

def production_shift_date(at_dt=None):
    return production_shift_start(at_dt).date()


def previous_shift_recovery_state(line_id, shift_start=None):
    """Describe stale line workflow left open from before the current 07:00 shift.

    This is read-only. A Leader explicitly performs recovery from Leader Setup;
    we never silently close a plan when somebody opens a page.
    """
    shift_start = shift_start or production_shift_start()
    state = {"active_plans": [], "changeovers": [], "first_board_gates": [],
             "stale_status": None, "shift_start": shift_start}
    with get_cursor() as cur:
        cur.execute("""
            SELECT pp.*, m.name AS model_name
            FROM production_plans pp
            JOIN models m ON m.id=pp.model_id
            WHERE pp.line_id=%s AND pp.status='active'
              AND pp.created_at < %s
              AND (pp.started_at IS NULL OR pp.started_at < %s)
            ORDER BY pp.created_at, pp.seq
        """, (line_id, shift_start, shift_start))
        state["active_plans"] = cur.fetchall()

        # A previous-shift changeover can remain either unfinished or done but
        # still waiting for its old target plan to start. Both states can block
        # today's Line Board unless explicitly retired during recovery.
        cur.execute("""
            SELECT c.*, fp.seq AS from_seq, fm.name AS from_model_name,
                   tp.seq AS to_seq, tm.name AS to_model_name,
                   tp.status AS to_plan_status, tp.created_at AS to_plan_created_at
            FROM changeovers c
            LEFT JOIN production_plans fp ON fp.id=c.from_plan_id
            LEFT JOIN models fm ON fm.id=fp.model_id
            LEFT JOIN production_plans tp ON tp.id=c.to_plan_id
            LEFT JOIN models tm ON tm.id=tp.model_id
            WHERE c.line_id=%s AND c.stopped_at < %s
              AND (c.to_plan_id IS NULL OR tp.created_at < %s)
              AND (c.changeover_done_at IS NULL OR
                   (c.changeover_done_at < %s AND c.production_started_at IS NULL))
            ORDER BY c.id DESC
        """, (line_id, shift_start, shift_start, shift_start))
        state["changeovers"] = cur.fetchall()

        cur.execute("""
            SELECT pp.id, pp.seq, pp.model_id, pp.created_at, pp.first_board_5_started_at,
                   m.name AS model_name, pp.first_board_5_result
            FROM production_plans pp JOIN models m ON m.id=pp.model_id
            WHERE pp.line_id=%s AND pp.created_at < %s
              AND pp.status='pending' AND pp.first_board_5_started_at IS NOT NULL
              AND pp.first_board_5_started_at < %s
              AND (pp.first_board_5_confirmed_at IS NULL OR pp.first_board_5_result<>'ok')
            ORDER BY pp.created_at, pp.seq
        """, (line_id, shift_start, shift_start))
        state["first_board_gates"] = cur.fetchall()

        cur.execute("""
            SELECT changed_at, status, note
            FROM line_status_log
            WHERE line_id=%s AND changed_at < %s
            ORDER BY changed_at DESC LIMIT 1
        """, (line_id, shift_start))
        prior_status = cur.fetchone()
        cur.execute("""
            SELECT COUNT(*) AS n FROM line_status_log
            WHERE line_id=%s AND changed_at >= %s
        """, (line_id, shift_start))
        has_current_shift_status = int(cur.fetchone()["n"] or 0) > 0
        if prior_status and prior_status.get("status") in ("running", "paused") and not has_current_shift_status:
            state["stale_status"] = prior_status
    # Old incomplete 1st Board gates are retained for historical audit, but
    # they no longer block the current shift (get_open_first_board_5 is shift-scoped).
    # Only active plan/changeover/stale running-status state needs recovery.
    state["requires_recovery"] = bool(
        state["active_plans"] or state["changeovers"] or state["stale_status"]
    )
    return state


def recover_previous_shift_line(line_id, recovered_by, shift_start=None):
    """Close stale prior-shift plan/changeover state at the new shift boundary.

    The historical completion timestamp is the 07:00 boundary, not the time the
    Leader clicks the button, so today's counts are not silently added to the
    previous shift's plan. Old pending plans remain historical and are not
    moved into today's queue. Current-shift active plans prevent recovery.
    """
    shift_start = shift_start or production_shift_start()
    shift_end = shift_start + timedelta(days=1)
    state = previous_shift_recovery_state(line_id, shift_start)
    if not state["requires_recovery"]:
        return {"active_closed": 0, "changeovers_closed": 0, "status_reset": False,
                "message": "No stale previous-shift state was found."}

    with get_cursor() as cur:
        cur.execute("""
            SELECT COUNT(*) AS n FROM production_plans
            WHERE line_id=%s AND status='active'
              AND created_at >= %s AND created_at < %s
        """, (line_id, shift_start, shift_end))
        if int(cur.fetchone()["n"] or 0):
            raise ValueError("This line already has an active plan for the current shift. Recovery was cancelled to protect today's production.")

        # Close only previous-shift active plans. The plan and count logs remain
        # intact; completed_at at 07:00 clips yesterday's plan metrics at rollover.
        cur.execute("""
            UPDATE production_plans
            SET status='done', completed_at=%s
            WHERE line_id=%s AND status='active'
              AND created_at < %s AND (started_at IS NULL OR started_at < %s)
        """, (shift_start, line_id, shift_start, shift_start))
        active_closed = cur.rowcount

        # Finish prior-shift changeovers and retire their stale "awaiting start"
        # marker so that it cannot select a plan from yesterday on today's board.
        cur.execute("""
            UPDATE changeovers c
            LEFT JOIN production_plans tp ON tp.id=c.to_plan_id
            SET c.changeover_done_at=COALESCE(c.changeover_done_at, %s),
                c.duration_seconds=COALESCE(c.duration_seconds,
                    GREATEST(0,TIMESTAMPDIFF(SECOND,c.stopped_at,%s))),
                c.production_started_at=COALESCE(c.production_started_at, %s),
                c.production_started_by=COALESCE(c.production_started_by, %s),
                c.note=CONCAT(COALESCE(c.note,''),
                    ' [Recovered at new production-shift boundary; previous-shift workflow retired]')
            WHERE c.line_id=%s AND c.stopped_at < %s
              AND (c.to_plan_id IS NULL OR tp.created_at < %s)
              AND (c.changeover_done_at IS NULL OR
                   (c.changeover_done_at < %s AND c.production_started_at IS NULL))
        """, (shift_start, shift_start, shift_start, recovered_by, line_id,
              shift_start, shift_start, shift_start))
        changeovers_closed = cur.rowcount

        # Preserve old qualification records as incomplete historical data. The
        # current-shift Line Board lookup below excludes these old gates, so an
        # unfinished 1st Board cannot block a new day's plan.
        cur.execute("""
            SELECT COUNT(*) AS n FROM line_status_log
            WHERE line_id=%s AND changed_at >= %s
        """, (line_id, shift_start))
        status_exists = int(cur.fetchone()["n"] or 0) > 0

    status_reset = False
    if not status_exists:
        set_line_status(
            line_id, "stopped", recovered_by,
            note="Recovered stale previous-shift line state at 07:00 production-shift boundary",
            changed_at=shift_start,
        )
        status_reset = True

    return {"active_closed": active_closed, "changeovers_closed": changeovers_closed,
            "status_reset": status_reset,
            "message": "Previous-shift workflow closed at the shift boundary. Historical plans and count records were preserved."}

def list_plans_for_shift(line_id, shift_start=None, include_cancelled=True):
    """List only plans belonging to one 07:00-to-07:00 production shift."""
    shift_start = shift_start or production_shift_start()
    shift_end = shift_start + timedelta(days=1)
    with get_cursor() as cur:
        sql = """SELECT pp.*, m.name AS model_name, m.count_unit, m.pieces_per_count,
                         m.ideal_cycle_time_seconds,
                         u.full_name AS created_by_name
                  FROM production_plans pp JOIN models m ON m.id=pp.model_id
                  LEFT JOIN users u ON u.id=pp.created_by
                  WHERE pp.line_id=%s AND pp.created_at >= %s AND pp.created_at < %s"""
        params=[line_id, shift_start, shift_end]
        if not include_cancelled:
            sql += " AND pp.status <> 'cancelled'"
        sql += " ORDER BY pp.seq, pp.id"
        cur.execute(sql, params)
        return cur.fetchall()

def list_started_plans_overlapping_range(line_id, start_at, end_at, include_cancelled=False):
    """List production plans that actually ran during [start_at, end_at).

    Historical breakdowns must be based on started_at/completed_at, not
    created_at: leaders may create tomorrow's (or a later shift's) plans in
    advance, and a plan created on the previous calendar day can still have
    production during the selected history date.
    """
    if not line_id or not start_at or not end_at or end_at <= start_at:
        return []
    with get_cursor() as cur:
        sql = """SELECT pp.*, m.name AS model_name, m.count_unit,
                         m.pieces_per_count, m.ideal_cycle_time_seconds,
                         u.full_name AS created_by_name
                  FROM production_plans pp
                  JOIN models m ON m.id=pp.model_id
                  LEFT JOIN users u ON u.id=pp.created_by
                  WHERE pp.line_id=%s
                    AND pp.started_at IS NOT NULL
                    AND pp.started_at < %s
                    AND (pp.completed_at IS NULL OR pp.completed_at > %s)"""
        params = [line_id, end_at, start_at]
        if not include_cancelled:
            sql += " AND pp.status <> 'cancelled'"
        sql += " ORDER BY pp.started_at, pp.seq, pp.id"
        cur.execute(sql, params)
        return cur.fetchall()


def active_plan_for_shift(line_id, shift_start=None):
    shift_start = shift_start or production_shift_start()
    shift_end = shift_start + timedelta(days=1)
    with get_cursor() as cur:
        cur.execute("""SELECT pp.*, m.name AS model_name, m.count_unit, m.pieces_per_count,
                             m.ideal_cycle_time_seconds
                      FROM production_plans pp JOIN models m ON m.id=pp.model_id
                      WHERE pp.line_id=%s AND pp.status='active'
                        AND pp.created_at >= %s AND pp.created_at < %s
                      ORDER BY pp.seq LIMIT 1""", (line_id, shift_start, shift_end))
        return cur.fetchone()

def next_pending_plan_for_shift(line_id, shift_start=None):
    shift_start = shift_start or production_shift_start()
    shift_end = shift_start + timedelta(days=1)
    with get_cursor() as cur:
        cur.execute("""SELECT pp.*, m.name AS model_name, m.count_unit, m.pieces_per_count,
                             m.ideal_cycle_time_seconds
                      FROM production_plans pp JOIN models m ON m.id=pp.model_id
                      WHERE pp.line_id=%s AND pp.status='pending'
                        AND pp.created_at >= %s AND pp.created_at < %s
                      ORDER BY pp.seq LIMIT 1""", (line_id, shift_start, shift_end))
        return cur.fetchone()

def _next_plan_seq(cur, line_id):
    cur.execute("SELECT COALESCE(MAX(seq),0)+1 AS n FROM production_plans WHERE line_id=%s", (line_id,))
    return int(cur.fetchone()["n"])

def create_plan(line_id, model_id, planned_qty, created_by, created_at=None,
                solder_paste_thawing_applied=False):
    created_at = created_at or datetime.now()
    planned_qty = int(planned_qty)
    if planned_qty <= 0:
        raise ValueError("Planned quantity must be greater than zero.")
    shift_start = production_shift_start(created_at)
    shift_end = shift_start + timedelta(days=1)
    with get_cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(seq),0)+1 AS n FROM production_plans WHERE line_id=%s AND created_at >= %s AND created_at < %s", (line_id, shift_start, shift_end))
        seq = int(cur.fetchone()["n"])
        cur.execute("""INSERT INTO production_plans
            (line_id,seq,model_id,planned_qty,status,created_by,created_at,
             solder_paste_thawing_applied)
            VALUES (%s,%s,%s,%s,'pending',%s,%s,%s)""",
            (line_id,seq,model_id,planned_qty,created_by,created_at,
             1 if solder_paste_thawing_applied else 0))
        return cur.lastrowid

def update_plan_quantity(plan_id, planned_qty):
    """Update Planned PCS for the current active plan or a succeeding pending plan.

    Completed and cancelled plans are intentionally immutable. This changes
    only the planned quantity; actual counter history is not modified.
    """
    planned_qty = int(planned_qty)
    if planned_qty <= 0:
        raise ValueError("Planned quantity must be greater than zero.")
    with get_cursor() as cur:
        cur.execute(
            "UPDATE production_plans SET planned_qty=%s "
            "WHERE id=%s AND status IN ('active','pending')",
            (planned_qty, plan_id),
        )
        return cur.rowcount > 0


def update_plan_solder_paste_thawing(plan_id, applied):
    """Update the first plan's daily thawing confirmation while pending/active.

    New plans default to no thawing. This lets a Leader correct the daily
    confirmation while the first model is already running; metrics reload the
    plan row on each graph refresh, so the target adjustment updates live.
    Only the first non-cancelled plan of the production day can carry this flag.
    """
    plan_id = int(plan_id)
    requested = 1 if applied else 0
    with get_cursor() as cur:
        cur.execute(
            """SELECT pp.id, pp.line_id, pp.seq, pp.status, pp.created_at,
                      m.solder_paste_thawing_required
               FROM production_plans pp
               JOIN models m ON m.id=pp.model_id
               WHERE pp.id=%s FOR UPDATE""",
            (plan_id,),
        )
        row = cur.fetchone()
        if not row or str(row.get("status") or "").lower() not in ("pending", "active"):
            return False
        if requested and not bool(row.get("solder_paste_thawing_required")):
            return False
        shift_start = production_shift_start(row.get("created_at") or datetime.now())
        shift_end = shift_start + timedelta(days=1)
        cur.execute(
            """SELECT COUNT(*) AS n FROM production_plans
               WHERE line_id=%s AND created_at >= %s AND created_at < %s
                 AND status <> 'cancelled' AND seq < %s""",
            (row["line_id"], shift_start, shift_end, row["seq"]),
        )
        prior = cur.fetchone() or {}
        if int(prior.get("n") or 0) > 0:
            return False
        cur.execute(
            "UPDATE production_plans SET solder_paste_thawing_applied=%s WHERE id=%s",
            (requested, plan_id),
        )
        # MySQL may report rowcount=0 when the selected value is already set;
        # this is still a successful, valid save operation.
        return True


def list_plans(line_id, include_cancelled=True):
    with get_cursor() as cur:
        sql = """SELECT pp.*, m.name AS model_name, m.count_unit, m.pieces_per_count,
                         u.full_name AS created_by_name
                  FROM production_plans pp JOIN models m ON m.id=pp.model_id
                  LEFT JOIN users u ON u.id=pp.created_by
                  WHERE pp.line_id=%s"""
        params=[line_id]
        if not include_cancelled:
            sql += " AND pp.status <> 'cancelled'"
        sql += " ORDER BY pp.seq, pp.id"
        cur.execute(sql, params)
        return cur.fetchall()

def get_plan(plan_id):
    with get_cursor() as cur:
        cur.execute("""SELECT pp.*, m.name AS model_name, m.count_unit, m.pieces_per_count,
                             m.ideal_cycle_time_seconds
                      FROM production_plans pp JOIN models m ON m.id=pp.model_id
                      WHERE pp.id=%s""", (plan_id,))
        return cur.fetchone()

def active_plan(line_id):
    with get_cursor() as cur:
        cur.execute("""SELECT pp.*, m.name AS model_name, m.count_unit, m.pieces_per_count,
                             m.ideal_cycle_time_seconds
                      FROM production_plans pp JOIN models m ON m.id=pp.model_id
                      WHERE pp.line_id=%s AND pp.status='active' ORDER BY pp.seq LIMIT 1""", (line_id,))
        return cur.fetchone()

def next_pending_plan(line_id):
    with get_cursor() as cur:
        cur.execute("""SELECT pp.*, m.name AS model_name, m.count_unit, m.pieces_per_count,
                             m.ideal_cycle_time_seconds
                      FROM production_plans pp JOIN models m ON m.id=pp.model_id
                      WHERE pp.line_id=%s AND pp.status='pending' ORDER BY pp.seq LIMIT 1""", (line_id,))
        return cur.fetchone()

def cancel_plan(plan_id, cancelled_by=None):
    # If a pending plan is cancelled/removed, any changeover that was waiting
    # to start that plan is no longer valid. Close that stale changeover so the
    # line can proceed to the next pending plan instead of remaining blocked.
    with get_cursor() as cur:
        cur.execute("UPDATE production_plans SET status='cancelled' WHERE id=%s AND status='pending'", (plan_id,))
        changed = cur.rowcount > 0
        if changed:
            cur.execute(
                "UPDATE changeovers SET changeover_done_at=COALESCE(changeover_done_at,NOW()), "
                "duration_seconds=CASE WHEN changeover_done_at IS NULL "
                "THEN GREATEST(0,TIMESTAMPDIFF(SECOND,stopped_at,NOW())) ELSE duration_seconds END "
                "WHERE to_plan_id=%s AND changeover_done_at IS NULL",
                (plan_id,),
            )
        return changed

def complete_plan(plan_id, completed_at=None):
    completed_at = completed_at or datetime.now()
    with get_cursor() as cur:
        cur.execute("UPDATE production_plans SET status='done', completed_at=%s WHERE id=%s AND status='active'", (completed_at, plan_id))
        return cur.rowcount > 0

def start_plan(plan_id, started_by, started_at=None):
    started_at = started_at or datetime.now()
    with get_cursor() as cur:
        cur.execute("SELECT * FROM production_plans WHERE id=%s FOR UPDATE", (plan_id,))
        plan = cur.fetchone()
        if not plan or plan["status"] != "pending":
            raise ValueError("Plan is no longer pending.")
        cur.execute("SELECT first_board_5_started_at, first_board_5_result FROM production_plans WHERE id=%s", (plan_id,))
        gate = cur.fetchone()
        cur.execute("SELECT first_board_5_required FROM `lines` WHERE id=%s", (plan["line_id"],))
        gate_line = cur.fetchone()
        if gate_line and gate_line.get("first_board_5_required") and (not gate or gate.get("first_board_5_result") != "ok"):
            raise ValueError("1st Board and 1st 5 confirmation must be OK before production can start.")
        cur.execute("SELECT COUNT(*) AS c FROM production_plans WHERE line_id=%s AND status='active'", (plan["line_id"],))
        if cur.fetchone()["c"]:
            raise ValueError("Another production plan is already active on this line.")
        cur.execute("UPDATE production_plans SET status='active', started_at=%s WHERE id=%s", (started_at, plan_id))
        # The production plan is the authoritative source for the model while
        # it is running.  Write that model into the line model timeline at the
        # exact plan start so every dashboard/metric view carries the model
        # selected in Leader Setup.  Do not call set_current_model() here
        # because that helper intentionally inserts an auto-stopped status for
        # manual model changes; starting a queued plan must remain running.
        cur.execute(
            "INSERT INTO line_model_log (line_id, model_id, set_at, set_by, note) "
            "VALUES (%s, %s, %s, %s, %s)",
            (plan["line_id"], plan["model_id"], started_at, started_by,
             f"Plan #{plan['seq']} started"),
        )
        return plan

def create_changeover(line_id, from_plan_id=None, to_plan_id=None, stopped_by=None, stopped_at=None, note=None):
    stopped_at = stopped_at or datetime.now()
    with get_cursor() as cur:
        cur.execute("""INSERT INTO changeovers
            (line_id,from_plan_id,to_plan_id,stopped_at,stopped_by,note)
            VALUES (%s,%s,%s,%s,%s,%s)""",
            (line_id,from_plan_id,to_plan_id,stopped_at,stopped_by,note))
        return cur.lastrowid

def get_open_changeover(line_id):
    with get_cursor() as cur:
        cur.execute("""SELECT c.*, fp.seq AS from_seq, fm.name AS from_model_name,
                             tp.seq AS to_seq, tm.name AS to_model_name
                      FROM changeovers c
                      LEFT JOIN production_plans fp ON fp.id=c.from_plan_id
                      LEFT JOIN models fm ON fm.id=fp.model_id
                      LEFT JOIN production_plans tp ON tp.id=c.to_plan_id
                      LEFT JOIN models tm ON tm.id=tp.model_id
                      WHERE c.line_id=%s AND c.changeover_done_at IS NULL
                        AND (c.to_plan_id IS NULL OR tp.status='pending')
                      ORDER BY c.id DESC LIMIT 1""", (line_id,))
        return cur.fetchone()

def changeover_for_plan(plan_id):
    """Return the most recent incoming changeover for a production plan."""
    with get_cursor() as cur:
        cur.execute("""SELECT * FROM changeovers
                       WHERE to_plan_id=%s
                       ORDER BY id DESC LIMIT 1""", (int(plan_id),))
        return cur.fetchone()


def get_awaiting_start_changeover(line_id):
    with get_cursor() as cur:
        cur.execute("""SELECT c.*, fp.seq AS from_seq, fm.name AS from_model_name,
                             tp.seq AS to_seq, tm.name AS to_model_name
                      FROM changeovers c
                      LEFT JOIN production_plans fp ON fp.id=c.from_plan_id
                      LEFT JOIN models fm ON fm.id=fp.model_id
                      LEFT JOIN production_plans tp ON tp.id=c.to_plan_id
                      LEFT JOIN models tm ON tm.id=tp.model_id
                      WHERE c.line_id=%s AND c.changeover_done_at IS NOT NULL
                        AND c.production_started_at IS NULL
                        AND (c.to_plan_id IS NULL OR tp.status='pending')
                      ORDER BY c.id DESC LIMIT 1""", (line_id,))
        return cur.fetchone()

def get_changeover_allowed_minutes(changeover_id):
    with get_cursor() as cur:
        cur.execute("""SELECT COALESCE(NULLIF(TRIM(fm.mother_model_name),''),fm.name) AS from_base_model,
                             COALESCE(NULLIF(TRIM(tm.mother_model_name),''),tm.name) AS to_base_model
                      FROM changeovers c
                      LEFT JOIN production_plans fp ON fp.id=c.from_plan_id
                      LEFT JOIN models fm ON fm.id=fp.model_id
                      LEFT JOIN production_plans tp ON tp.id=c.to_plan_id
                      LEFT JOIN models tm ON tm.id=tp.model_id
                      WHERE c.id=%s""", (int(changeover_id),))
        row=cur.fetchone()
    if not row:
        return 30
    return get_base_model_changeover_allowed_minutes(row.get("from_base_model"), row.get("to_base_model"))


def mark_changeover_done(changeover_id, done_by, done_at=None, operator_remarks=None):
    """Complete changeover and create one raw Andon downtime event for any over-limit time."""
    done_at = done_at or datetime.now()
    with get_conn() as conn:
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("""SELECT c.*, fp.model_id AS from_model_id,
                                      fm.name AS from_model_name,
                                      COALESCE(NULLIF(TRIM(fm.mother_model_name),''),fm.name) AS from_base_model,
                                      tp.model_id AS to_model_id,
                                      tm.name AS to_model_name,
                                      COALESCE(NULLIF(TRIM(tm.mother_model_name),''),tm.name) AS to_base_model
                               FROM changeovers c
                               LEFT JOIN production_plans fp ON fp.id=c.from_plan_id
                               LEFT JOIN models fm ON fm.id=fp.model_id
                               LEFT JOIN production_plans tp ON tp.id=c.to_plan_id
                               LEFT JOIN models tm ON tm.id=tp.model_id
                               WHERE c.id=%s FOR UPDATE""", (int(changeover_id),))
                row = cur.fetchone()
                if not row or row.get("changeover_done_at") is not None:
                    conn.rollback()
                    return False
                duration = max(0, int((done_at-row["stopped_at"]).total_seconds()))
                from_base = (row.get("from_base_model") or "").strip()
                to_base = (row.get("to_base_model") or "").strip()
                allowed_minutes = 30
                if from_base and to_base:
                    cur.execute("""SELECT allowed_minutes FROM base_model_changeover_settings
                                   WHERE pair_key=%s""",
                                (_base_model_transition_key(from_base, to_base),))
                    setting = cur.fetchone()
                    if setting:
                        allowed_minutes = max(0, int(setting.get("allowed_minutes") or 0))
                cur.execute("""UPDATE changeovers
                               SET changeover_done_at=%s,duration_seconds=%s,
                                   changeover_done_by=%s,operator_remarks=%s
                               WHERE id=%s AND changeover_done_at IS NULL""",
                            (done_at, duration, done_by, operator_remarks or None, int(changeover_id)))
                if cur.rowcount != 1:
                    conn.rollback()
                    return False
                overrun_start = row["stopped_at"] + timedelta(minutes=allowed_minutes)
                if done_at > overrun_start and row.get("from_model_id") and row.get("to_model_id"):
                    _create_system_downtime_event(
                        cur, line_id=row["line_id"], reported_by=done_by,
                        start_at=overrun_start, stop_at=done_at,
                        details="Model Changeover", operator_remarks=operator_remarks,
                        auto_source="changeover", auto_source_id=int(changeover_id),
                    )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise

def _first_board_plan_row(plan_id):
    with get_cursor() as cur:
        cur.execute("""
            SELECT pp.*, m.name AS model_name, m.count_unit, m.pieces_per_count,
                   m.ideal_cycle_time_seconds,
                   u.full_name AS first_board_confirmed_by_name
            FROM production_plans pp
            JOIN models m ON m.id=pp.model_id
            LEFT JOIN users u ON u.id=pp.first_board_5_confirmed_by
            WHERE pp.id=%s
        """, (plan_id,))
        return cur.fetchone()


def get_open_first_board_5(line_id):
    """Return the pending-plan 1st Board / 1st 5 gate currently in progress."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT pp.*, m.name AS model_name, m.count_unit, m.pieces_per_count,
                   m.ideal_cycle_time_seconds,
                   u.full_name AS first_board_confirmed_by_name
            FROM production_plans pp
            JOIN models m ON m.id=pp.model_id
            LEFT JOIN users u ON u.id=pp.first_board_5_confirmed_by
            WHERE pp.line_id=%s
              AND pp.created_at >= %s AND pp.created_at < %s
              AND pp.status='pending'
              AND pp.first_board_5_started_at IS NOT NULL
              AND (pp.first_board_5_confirmed_at IS NULL OR pp.first_board_5_result<>'ok')
            ORDER BY pp.seq
            LIMIT 1
        """, (line_id, production_shift_start(), production_shift_end()))
        return cur.fetchone()


def begin_first_board_5(plan_id, started_by=None, started_at=None):
    """Start the pre-production 1st Board / 1st 5 gate for a pending plan.

    The plan remains pending and production remains stopped. The timer is
    intentionally started only once so retries/NG confirmations continue to
    measure the total time spent before the eventual OK confirmation.
    """
    started_at = started_at or datetime.now()
    with get_cursor() as cur:
        cur.execute("SELECT id,status,first_board_5_started_at FROM production_plans WHERE id=%s FOR UPDATE", (plan_id,))
        row = cur.fetchone()
        if not row or row["status"] != "pending":
            return False
        if row.get("first_board_5_started_at") is None:
            cur.execute("""
                UPDATE production_plans
                SET first_board_5_started_at=%s,
                    first_board_5_result='pending',
                    first_board_5_confirmed_at=NULL,
                    first_board_5_duration_seconds=NULL,
                    first_board_5_confirmed_by=NULL,
                    first_board_checked=0,
                    first_five_checked=0,
                    first_board_5_remarks=NULL
                WHERE id=%s AND status='pending'
            """, (started_at, plan_id))
        return True


def first_board_5_for_plan(plan_id):
    return _first_board_plan_row(plan_id)


def confirm_first_board_5(plan_id, confirmed_by, result, first_board_checked=False,
                          first_five_checked=False, remarks=None, confirmed_at=None):
    """Save 1st Board / 1st 5 confirmation and log only allowance excess as Andon downtime."""
    confirmed_at = confirmed_at or datetime.now()
    result = str(result).strip().lower()
    if result not in {"ok", "ng", "pending"}:
        raise ValueError("Invalid first-board/first-five result.")
    if result == "ok" and not (first_board_checked and first_five_checked):
        raise ValueError("Both 1st Board and 1st 5 checks must be confirmed before recording OK.")

    with get_conn() as conn:
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("""SELECT id, line_id, model_id, first_board_5_started_at,
                                      first_board_5_confirmed_at, status
                               FROM production_plans WHERE id=%s FOR UPDATE""", (int(plan_id),))
                row = cur.fetchone()
                if not row or row["status"] != "pending" or row.get("first_board_5_started_at") is None:
                    conn.rollback()
                    return False
                if result == "ok":
                    duration = max(0, int((confirmed_at-row["first_board_5_started_at"]).total_seconds()))
                    cur.execute("""UPDATE production_plans
                                   SET first_board_5_result='ok', first_board_5_confirmed_at=%s,
                                       first_board_5_duration_seconds=%s, first_board_5_confirmed_by=%s,
                                       first_board_checked=%s, first_five_checked=%s,
                                       first_board_5_remarks=%s
                                   WHERE id=%s AND status='pending' AND first_board_5_confirmed_at IS NULL""",
                                (confirmed_at, duration, confirmed_by, 1, 1, remarks, int(plan_id)))
                    if cur.rowcount != 1:
                        conn.rollback()
                        return False
                    cur.execute("SELECT allowed_minutes FROM model_first_board_settings WHERE model_id=%s", (int(row["model_id"]),))
                    setting = cur.fetchone()
                    allowed_minutes = max(0, int(setting["allowed_minutes"])) if setting else 30
                    overrun_start = row["first_board_5_started_at"] + timedelta(minutes=allowed_minutes)
                    if confirmed_at > overrun_start:
                        _create_system_downtime_event(
                            cur, line_id=row["line_id"], reported_by=confirmed_by,
                            start_at=overrun_start, stop_at=confirmed_at,
                            details="First Board Confirmation", operator_remarks=remarks,
                            auto_source="first_board", auto_source_id=int(plan_id),
                        )
                    # Prevent report-time repair from recreating a system event
                    # after an Admin intentionally deletes it later.
                    cur.execute("UPDATE production_plans SET first_board_downtime_handled=1 WHERE id=%s", (int(plan_id),))
                elif result == "ng":
                    cur.execute("""UPDATE production_plans
                                   SET first_board_5_result='ng', first_board_5_confirmed_at=NULL,
                                       first_board_5_duration_seconds=NULL, first_board_5_confirmed_by=%s,
                                       first_board_checked=%s, first_five_checked=%s,
                                       first_board_5_remarks=%s
                                   WHERE id=%s AND status='pending'""",
                                (confirmed_by, 1 if first_board_checked else 0,
                                 1 if first_five_checked else 0, remarks, int(plan_id)))
                else:
                    cur.execute("""UPDATE production_plans
                                   SET first_board_5_result='pending', first_board_5_confirmed_at=NULL,
                                       first_board_5_duration_seconds=NULL, first_board_5_confirmed_by=NULL,
                                       first_board_checked=%s, first_five_checked=%s, first_board_5_remarks=%s
                                   WHERE id=%s AND status='pending'""",
                                (1 if first_board_checked else 0, 1 if first_five_checked else 0, remarks, int(plan_id)))
                changed = cur.rowcount > 0
            conn.commit()
            return changed
        except Exception:
            conn.rollback()
            raise

def list_first_board_5_for_range(line_id, start_at, end_at):
    """Return all 1st Board / 1st 5 gates overlapping a report period."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT pp.id AS plan_id, pp.line_id, pp.seq, pp.planned_qty, pp.status,
                   pp.first_board_5_started_at, pp.first_board_5_result,
                   pp.first_board_5_confirmed_at, pp.first_board_5_duration_seconds,
                   pp.first_board_5_confirmed_by, pp.first_board_checked,
                   pp.first_five_checked, pp.first_board_5_remarks,
                   pp.model_id, m.name AS model_name,
                   COALESCE(fbs.allowed_minutes, 30) AS first_board_allowed_minutes,
                   u.full_name AS confirmed_by_name
            FROM production_plans pp
            JOIN models m ON m.id=pp.model_id
            LEFT JOIN model_first_board_settings fbs ON fbs.model_id=pp.model_id
            LEFT JOIN users u ON u.id=pp.first_board_5_confirmed_by
            WHERE pp.line_id=%s
              AND pp.first_board_5_started_at < %s
              AND COALESCE(pp.first_board_5_confirmed_at, %s) >= %s
            ORDER BY pp.first_board_5_started_at
        """, (line_id, end_at, end_at, start_at))
        return cur.fetchall()


def set_first_board_5_result(changeover_id, confirmed_by, result, confirmed_at=None):
    """Legacy compatibility for the v78 changeover-only gate."""
    confirmed_at = confirmed_at or datetime.now()
    result = str(result).strip().lower()
    if result not in {"ok", "ng", "pending"}:
        raise ValueError("Invalid first-board/first-five result.")
    with get_cursor() as cur:
        cur.execute("""SELECT changeover_done_at, production_started_at
                       FROM changeovers WHERE id=%s""", (changeover_id,))
        row = cur.fetchone()
        if not row or row["changeover_done_at"] is None or row["production_started_at"] is not None:
            return False
        if result == "ok":
            cur.execute("""UPDATE changeovers
                           SET first_board_5_result='ok', first_board_5_confirmed_at=%s,
                               first_board_5_confirmed_by=%s
                           WHERE id=%s AND changeover_done_at IS NOT NULL
                             AND production_started_at IS NULL""",
                        (confirmed_at, confirmed_by, changeover_id))
        else:
            cur.execute("""UPDATE changeovers
                           SET first_board_5_result=%s, first_board_5_confirmed_at=NULL,
                               first_board_5_confirmed_by=NULL
                           WHERE id=%s AND changeover_done_at IS NOT NULL
                             AND production_started_at IS NULL""", (result, changeover_id))
        return cur.rowcount > 0


def mark_changeover_started(changeover_id, started_by, started_at=None):
    started_at = started_at or datetime.now()
    with get_cursor() as cur:
        cur.execute("SELECT changeover_done_at, production_started_at, to_plan_id FROM changeovers WHERE id=%s", (changeover_id,))
        row=cur.fetchone()
        if not row or row["changeover_done_at"] is None or row["production_started_at"] is not None:
            return False
        cur.execute("UPDATE changeovers SET production_started_at=%s,production_started_by=%s WHERE id=%s", (started_at,started_by,changeover_id))
        return cur.rowcount>0

def actual_qty_since(line_id, start_at, end_at=None):
    return actual_for_range(line_id, start_at, end_at or datetime.now())

def recent_changeovers(line_id, limit=20):
    with get_cursor() as cur:
        cur.execute("""SELECT c.*, fp.seq AS from_seq, fm.name AS from_model_name,
                             tp.seq AS to_seq, tm.name AS to_model_name,
                             u.full_name AS stopped_by_name, d.full_name AS changeover_done_by_name,
                             s.full_name AS production_started_by_name
                      FROM changeovers c
                      LEFT JOIN production_plans fp ON fp.id=c.from_plan_id
                      LEFT JOIN models fm ON fm.id=fp.model_id
                      LEFT JOIN production_plans tp ON tp.id=c.to_plan_id
                      LEFT JOIN models tm ON tm.id=tp.model_id
                      LEFT JOIN users u ON u.id=c.stopped_by
                      LEFT JOIN users d ON d.id=c.changeover_done_by
                      LEFT JOIN users s ON s.id=c.production_started_by
                      WHERE c.line_id=%s ORDER BY c.id DESC LIMIT %s""", (line_id,limit))
        return cur.fetchall()

def changeovers_for_range(line_id, start_at, end_at):
    """Return changeovers in a date/time range with resolved From/To model names.

    The email report needs the joined model names; returning SELECT * from
    changeovers alone leaves from_model_name/to_model_name unavailable and
    causes the report to render an em dash even when the plan IDs are present.
    """
    with get_cursor() as cur:
        cur.execute("""SELECT c.*,
                             fp.seq AS from_seq, fm.name AS from_model_name,
                             tp.seq AS to_seq, tm.name AS to_model_name
                      FROM changeovers c
                      LEFT JOIN production_plans fp ON fp.id=c.from_plan_id
                      LEFT JOIN models fm ON fm.id=fp.model_id
                      LEFT JOIN production_plans tp ON tp.id=c.to_plan_id
                      LEFT JOIN models tm ON tm.id=tp.model_id
                      WHERE c.line_id=%s AND c.stopped_at < %s
                        AND COALESCE(c.production_started_at, c.changeover_done_at, c.stopped_at) >= %s
                      ORDER BY c.stopped_at""", (line_id,end_at,start_at))
        return cur.fetchall()

# ---------------------------------------------------------------------------
# PLC integration — per-line DM register + MR clear relay, resolved with a
# global fallback (plc_settings), and per-line connection info + polling
# state (line_plc_state).
# ---------------------------------------------------------------------------

def get_plc_settings():
    """Legacy compatibility only. PLC production settings are now stored per line."""
    with get_cursor() as cur:
        cur.execute("SELECT * FROM plc_settings WHERE id=1")
        return cur.fetchone()


def update_plc_settings(*args, **kwargs):
    # Kept only so older installations do not break if an old script calls it.
    return None


def get_line_plc_registers(line_id):
    with get_cursor() as cur:
        cur.execute("SELECT id, plc_dm_count AS dm_register, plc_mr_reset AS mr_clear_relay FROM `lines` WHERE id=%s", (line_id,))
        row=cur.fetchone()
        return row


def set_line_plc_registers(line_id, dm_register, mr_clear_relay):
    with get_cursor() as cur:
        cur.execute("UPDATE `lines` SET plc_dm_count=%s, plc_mr_reset=%s WHERE id=%s",
                    (dm_register, mr_clear_relay, line_id))


def clear_line_plc_registers(line_id):
    with get_cursor() as cur:
        cur.execute("UPDATE `lines` SET plc_dm_count=NULL, plc_mr_reset=NULL WHERE id=%s", (line_id,))


def resolve_plc_registers(line_id):
    """Return the line's dedicated (DM count, MR reset, is_configured).
    There is deliberately NO global fallback."""
    with get_cursor() as cur:
        cur.execute("SELECT plc_dm_count, plc_mr_reset FROM `lines` WHERE id=%s", (line_id,))
        row=cur.fetchone()
    if not row:
        return None, None, False
    dm=row.get("plc_dm_count"); mr=row.get("plc_mr_reset")
    return dm, mr, dm is not None and mr is not None


def update_line_plc_config(line_id, counting_source=None, plc_host=None, plc_port=None, plc_button_mr=None, plc_dm_count=None, plc_mr_reset=None):
    fields, params = [], []
    if counting_source is not None:
        fields.append("counting_source=%s"); params.append(counting_source)
    if plc_host is not None:
        fields.append("plc_host=%s"); params.append(plc_host)
    if plc_port is not None:
        fields.append("plc_port=%s"); params.append(plc_port)
    if plc_button_mr is not None:
        fields.append("plc_button_mr=%s"); params.append(plc_button_mr)
    if plc_dm_count is not None:
        fields.append("plc_dm_count=%s"); params.append(plc_dm_count)
    if plc_mr_reset is not None:
        fields.append("plc_mr_reset=%s"); params.append(plc_mr_reset)
    if not fields:
        return
    params.append(line_id)
    with get_cursor() as cur:
        cur.execute(f"UPDATE `lines` SET {', '.join(fields)} WHERE id=%s", params)


def list_plc_enabled_lines():
    """Every active line configured for automatic PLC DM counting with a
    reachable PLC host and dedicated DM/MR addresses."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT l.*, a.name AS area_name FROM `lines` l
            JOIN areas a ON a.id = l.area_id
            WHERE l.active=1 AND l.counting_source IN ('plc','both')
              AND l.plc_host IS NOT NULL AND l.plc_host <> ''
              AND l.plc_dm_count IS NOT NULL AND l.plc_mr_reset IS NOT NULL
        """)
        return cur.fetchall()


def get_line_plc_state(line_id):
    with get_cursor() as cur:
        cur.execute("SELECT * FROM line_plc_state WHERE line_id=%s", (line_id,))
        return cur.fetchone()


def upsert_line_plc_state(line_id, model_id=None, dm_register=None, last_raw_value=None,
                           last_button_value=None, last_ok=None, last_message=None, last_polled_at=None):
    """Full upsert — every call writes all six value columns (unlike the
    fields-omitted-are-untouched pattern used elsewhere in this file),
    since every caller in plc_service.py always has a complete, coherent
    picture of the current poll result to write in one shot."""
    last_polled_at = last_polled_at or datetime.now()
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO line_plc_state
                (line_id, model_id, dm_register, last_raw_value, last_button_value, last_polled_at, last_ok, last_message)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                model_id=VALUES(model_id), dm_register=VALUES(dm_register),
                last_raw_value=VALUES(last_raw_value), last_button_value=VALUES(last_button_value),
                last_polled_at=VALUES(last_polled_at), last_ok=VALUES(last_ok), last_message=VALUES(last_message)
            """,
            (line_id, model_id, dm_register, last_raw_value, last_button_value, last_polled_at, last_ok, last_message),
        )


def reset_plc_button_baseline(line_id):
    """Forget the previous PLC button state so the next poll establishes a
    fresh baseline without creating a phantom count."""
    with get_cursor() as cur:
        cur.execute("""
            UPDATE line_plc_state
            SET last_button_value=NULL, last_polled_at=%s, last_message=%s
            WHERE line_id=%s
        """, (datetime.now(), "Push-button baseline reset; waiting for next press.", line_id))


# ---------------------------------------------------------------------------
# Product counts
# ---------------------------------------------------------------------------

def add_count(line_id, qty, counted_by, source="tap", note=None, counted_at=None):
    counted_at = counted_at or datetime.now()
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO product_counts (line_id, counted_at, qty, counted_by, source, note) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (line_id, counted_at, qty, counted_by, source, note),
        )
        return cur.lastrowid


def undo_last_tap(line_id, user_id, within_seconds=60):
    """Remove the most recent tap by this user on this line, only if it's
    recent — a lightweight safety net for accidental double-taps."""
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id FROM product_counts
            WHERE line_id=%s AND counted_by=%s AND source='tap'
              AND counted_at >= %s
            ORDER BY id DESC LIMIT 1
            """,
            (line_id, user_id, datetime.now() - timedelta(seconds=within_seconds)),
        )
        row = cur.fetchone()
        if row:
            cur.execute("DELETE FROM product_counts WHERE id=%s", (row["id"],))
            return True
        return False


def actual_for_range(line_id, start, end):
    """Sum every recorded PCS increment in the explicit [start, end) range.

    ``product_counts.qty`` stores incremental production records, not a live
    cumulative counter snapshot.  A later counter reset/rebaseline must not
    erase quantities already logged earlier in the same production plan or
    reporting period.  Callers define the correct production boundary (for
    example, ``plan_count_start_at``); reset timestamps are retained separately
    for hardware-baseline diagnostics and must not clip historical output.

    Always return a plain int because PyMySQL may return Decimal for SUM().
    """
    if not start or not end or end <= start:
        return 0
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT COALESCE(SUM(qty),0) AS total FROM product_counts
            WHERE line_id=%s AND counted_at >= %s AND counted_at < %s
            """,
            (line_id, start, end),
        )
        return int(cur.fetchone()["total"])


def last_reset_before(line_id, at_dt):
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT reset_at FROM count_reset_log
            WHERE line_id=%s AND reset_at <= %s
            ORDER BY reset_at DESC LIMIT 1
            """,
            (line_id, at_dt),
        )
        row = cur.fetchone()
        return row["reset_at"] if row else None


def get_reset_log(line_id, upto_dt=None):
    """Every reset at/before `upto_dt`, ascending — lets a caller work out
    which reset applied at any given moment in-memory, in one query, instead
    of calling last_reset_before() separately for every window it needs."""
    upto_dt = upto_dt or datetime.now()
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT reset_at FROM count_reset_log
            WHERE line_id=%s AND reset_at <= %s
            ORDER BY reset_at
            """,
            (line_id, upto_dt),
        )
        return [r["reset_at"] for r in cur.fetchall()]


def get_counts_since(line_id, start, end):
    """Raw (counted_at, qty) rows in [start, end) in one query, so a caller
    computing several sub-window sums doesn't need a separate SUM() query
    per window."""
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT counted_at, qty FROM product_counts
            WHERE line_id=%s AND counted_at >= %s AND counted_at < %s
            ORDER BY counted_at
            """,
            (line_id, start, end),
        )
        return cur.fetchall()


def reset_count(line_id, reset_by, note=None, reset_at=None):
    reset_at = reset_at or datetime.now()
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO count_reset_log (line_id, reset_at, reset_by, note) "
            "VALUES (%s, %s, %s, %s)",
            (line_id, reset_at, reset_by, note),
        )


def recent_resets(line_id, limit=10):
    with get_cursor() as cur:
        cur.execute("""
            SELECT crl.*, u.full_name AS reset_by_name
            FROM count_reset_log crl
            LEFT JOIN users u ON u.id = crl.reset_by
            WHERE crl.line_id=%s
            ORDER BY crl.reset_at DESC
            LIMIT %s
        """, (line_id, limit))
        return cur.fetchall()


def recent_counts(line_id, limit=15):
    with get_cursor() as cur:
        cur.execute("""
            SELECT pc.*, u.full_name AS counted_by_name
            FROM product_counts pc
            LEFT JOIN users u ON u.id = pc.counted_by
            WHERE pc.line_id=%s
            ORDER BY pc.id DESC
            LIMIT %s
        """, (line_id, limit))
        return cur.fetchall()


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

def get_user_by_username(username):
    with get_cursor() as cur:
        cur.execute("SELECT * FROM users WHERE username=%s", (username,))
        return cur.fetchone()


def get_user(user_id):
    with get_cursor() as cur:
        cur.execute("SELECT * FROM users WHERE id=%s", (user_id,))
        return cur.fetchone()


def list_users():
    with get_cursor() as cur:
        cur.execute("""
            SELECT u.*, a.name AS area_name FROM users u
            LEFT JOIN areas a ON a.id = u.area_id
            ORDER BY role, username
        """)
        return cur.fetchall()


def list_leaders(area_id=None):
    """Users allowed to authorize a model change: any active Admin, plus
    active Leaders — scoped to `area_id` if given (the line's own area)."""
    with get_cursor() as cur:
        if area_id is not None:
            cur.execute("""
                SELECT * FROM users
                WHERE active=1 AND (role='admin' OR (role='leader' AND area_id=%s))
                ORDER BY role, full_name
            """, (area_id,))
        else:
            cur.execute("""
                SELECT * FROM users
                WHERE active=1 AND role IN ('admin','leader')
                ORDER BY role, full_name
            """)
        return cur.fetchall()


def list_area_leaders(area_id):
    """Return active Leader accounts assigned to one Area, for downtime forms."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT id, username, full_name, role, area_id
            FROM users
            WHERE active=1 AND role='leader' AND area_id=%s
            ORDER BY full_name, username
        """, (int(area_id),))
        return cur.fetchall()


def create_user(username, password_hash, full_name, role, area_id):
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO users (username, password_hash, full_name, role, area_id, active) "
            "VALUES (%s, %s, %s, %s, %s, 1)",
            (username, password_hash, full_name, role, area_id),
        )


def update_user(user_id, full_name=None, role=None, area_id=-1, active=None):
    """area_id=-1 sentinel means 'leave unchanged'; pass None explicitly to clear it."""
    fields, params = [], []
    if full_name is not None:
        fields.append("full_name=%s"); params.append(full_name)
    if role is not None:
        fields.append("role=%s"); params.append(role)
    if area_id != -1:
        fields.append("area_id=%s"); params.append(area_id)
    if active is not None:
        fields.append("active=%s"); params.append(active)
    if not fields:
        return
    params.append(user_id)
    with get_cursor() as cur:
        cur.execute(f"UPDATE users SET {', '.join(fields)} WHERE id=%s", params)


def reset_password(user_id, password_hash):
    with get_cursor() as cur:
        cur.execute("UPDATE users SET password_hash=%s WHERE id=%s", (password_hash, user_id))


def delete_user(user_id):
    with get_cursor() as cur:
        cur.execute("DELETE FROM users WHERE id=%s", (user_id,))


# ---------------------------------------------------------------------------
# Email alert settings (daily production summary)
# ---------------------------------------------------------------------------


def ensure_email_oauth_columns():
    """Add Outlook OAuth fields to older installations without breaking them."""
    with get_cursor() as cur:
        try:
            cur.execute("ALTER TABLE email_settings ADD COLUMN email_provider VARCHAR(32) NULL")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE email_settings ADD COLUMN outlook_client_id VARCHAR(128) NULL")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE email_settings ADD COLUMN outlook_account VARCHAR(255) NULL")
        except Exception:
            pass

def get_email_settings():
    with get_cursor() as cur:
        cur.execute("SELECT * FROM email_settings WHERE id=1")
        return cur.fetchone()


def get_area_email_settings(area_id):
    with get_cursor() as cur:
        cur.execute("""SELECT aes.*, a.name AS area_name
                       FROM area_email_settings aes JOIN areas a ON a.id=aes.area_id
                       WHERE aes.area_id=%s""", (int(area_id),))
        row = cur.fetchone()
    if row:
        return row
    area = get_area(area_id) or {}
    return {"area_id": int(area_id), "area_name": area.get("name", ""),
            "recipients": "", "cc": "", "send_times": "18:00", "enabled": 0,
            "last_sent_date": None, "last_sent_slot": None}


def list_area_email_settings(enabled_only=False):
    sql = """SELECT aes.*, a.name AS area_name
             FROM area_email_settings aes JOIN areas a ON a.id=aes.area_id"""
    if enabled_only:
        sql += " WHERE aes.enabled=1"
    sql += " ORDER BY a.name"
    with get_cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def save_area_email_settings(area_id, recipients, cc, send_times, enabled, updated_by=None):
    schedule_text = (send_times or "").strip()
    with get_cursor() as cur:
        cur.execute("""INSERT INTO area_email_settings
            (area_id, recipients, cc, send_times, enabled)
            VALUES (%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE recipients=VALUES(recipients), cc=VALUES(cc),
              send_times=VALUES(send_times), enabled=VALUES(enabled)""",
            (int(area_id), recipients or "", cc or "", schedule_text, int(bool(enabled))))


def mark_area_email_sent_slot(area_id, on_date=None, slot=None):
    on_date = on_date or date.today()
    with get_cursor() as cur:
        cur.execute("""UPDATE area_email_settings
                       SET last_sent_date=%s, last_sent_slot=%s WHERE area_id=%s""",
                    (on_date, slot, int(area_id)))


def get_role_page_permission(area_id, role, page_key):
    """Return an explicit permission, or None when the role should use defaults.

    Area-specific policies win; area_id=0 stores the global role/page policy.
    """
    scope = int(area_id or 0)
    with get_cursor() as cur:
        cur.execute("SELECT allowed FROM role_page_access WHERE area_id=%s AND role=%s AND page_key=%s",
                    (scope, role, page_key))
        row = cur.fetchone()
        if row is not None:
            return bool(row.get("allowed"))
        if scope != 0:
            cur.execute("SELECT allowed FROM role_page_access WHERE area_id=0 AND role=%s AND page_key=%s",
                        (role, page_key))
            row = cur.fetchone()
            if row is not None:
                return bool(row.get("allowed"))
    return None


def get_role_page_permissions_for_scope(area_id, role):
    scope = int(area_id or 0)
    with get_cursor() as cur:
        cur.execute("SELECT page_key, allowed FROM role_page_access WHERE area_id=0 AND role=%s", (role,))
        result = {r["page_key"]: bool(r["allowed"]) for r in cur.fetchall()}
        if scope:
            cur.execute("SELECT page_key, allowed FROM role_page_access WHERE area_id=%s AND role=%s", (scope, role))
            result.update({r["page_key"]: bool(r["allowed"]) for r in cur.fetchall()})
        return result


def save_role_page_permission(area_id, role, page_key, allowed, updated_by=None):
    scope = int(area_id or 0)
    with get_cursor() as cur:
        cur.execute("""INSERT INTO role_page_access
            (area_id, role, page_key, allowed, updated_by)
            VALUES (%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE allowed=VALUES(allowed), updated_by=VALUES(updated_by)""",
            (scope, role, page_key, int(bool(allowed)), updated_by))


def save_email_settings(sender_email, app_password_encrypted, recipients, cc,
                         send_time, enabled, send_times=None, email_provider=None,
                         outlook_client_id=None, outlook_account=None):
    """Save email settings. ``send_times`` is a comma-separated HH:MM list.

    ``send_time`` is retained for backward compatibility and stores the first
    configured time when possible.
    """
    schedule_text = (send_times or "").strip()
    if not schedule_text and send_time:
        try:
            schedule_text = send_time.strftime("%H:%M")
        except Exception:
            schedule_text = str(send_time)
    first_time = send_time
    if schedule_text:
        first = schedule_text.split(",")[0].strip()
        try:
            from datetime import time as _time
            hh, mm = [int(x) for x in first.split(":")[:2]]
            first_time = _time(hh, mm)
        except Exception:
            pass

    with get_cursor() as cur:
        if app_password_encrypted is None:
            cur.execute(
                """
                INSERT INTO email_settings
                    (id, sender_email, recipients, cc, send_time, send_times, enabled, email_provider, outlook_client_id, outlook_account)
                VALUES (1, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    sender_email=VALUES(sender_email), recipients=VALUES(recipients),
                    cc=VALUES(cc), send_time=VALUES(send_time),
                    send_times=VALUES(send_times), enabled=VALUES(enabled),
                    email_provider=VALUES(email_provider), outlook_client_id=VALUES(outlook_client_id),
                    outlook_account=VALUES(outlook_account)
                """,
                (sender_email, recipients, cc, first_time, schedule_text, enabled,
                 email_provider, outlook_client_id, outlook_account),
            )
        else:
            cur.execute(
                """
                INSERT INTO email_settings
                    (id, sender_email, app_password_encrypted, recipients, cc,
                     send_time, send_times, enabled, email_provider, outlook_client_id, outlook_account)
                VALUES (1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    sender_email=VALUES(sender_email),
                    app_password_encrypted=VALUES(app_password_encrypted),
                    recipients=VALUES(recipients), cc=VALUES(cc),
                    send_time=VALUES(send_time), send_times=VALUES(send_times),
                    enabled=VALUES(enabled), email_provider=VALUES(email_provider),
                    outlook_client_id=VALUES(outlook_client_id), outlook_account=VALUES(outlook_account)
                """,
                (sender_email, app_password_encrypted, recipients, cc,
                 first_time, schedule_text, enabled, email_provider, outlook_client_id,
                 outlook_account),
            )


def email_send_times(settings):
    """Return normalized unique HH:MM schedule entries from saved settings."""
    raw = (settings or {}).get("send_times") or (settings or {}).get("send_time")
    if not raw:
        return []
    if hasattr(raw, "total_seconds"):
        mins = int(raw.total_seconds() // 60)
        return [f"{mins // 60:02d}:{mins % 60:02d}"]
    if hasattr(raw, "strftime"):
        return [raw.strftime("%H:%M")]
    out = []
    for item in str(raw).replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            hh, mm = [int(x) for x in item.split(":")[:2]]
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                value = f"{hh:02d}:{mm:02d}"
                if value not in out:
                    out.append(value)
        except Exception:
            continue
    return out


def mark_email_sent_slot(on_date=None, slot=None):
    on_date = on_date or date.today()
    with get_cursor() as cur:
        cur.execute(
            "UPDATE email_settings SET last_sent_date=%s, last_sent_slot=%s WHERE id=1",
            (on_date, slot),
        )


def mark_email_sent_today(on_date=None):
    on_date = on_date or date.today()
    with get_cursor() as cur:
        cur.execute("UPDATE email_settings SET last_sent_date=%s WHERE id=1", (on_date,))


def log_email_send(trigger_type, provider, subject, recipients, status, message=""):
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO email_send_log
               (trigger_type, provider, subject, recipients, status, message)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (trigger_type, provider, subject, recipients, status, message),
        )

def recent_email_send_logs(limit=50):
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM email_send_log
               ORDER BY sent_at DESC, id DESC LIMIT %s""", (int(limit),)
        )
        return cur.fetchall()

# ---------------------------------------------------------------------------
# MTBF / MTTR monitoring functions
# ---------------------------------------------------------------------------

def list_mtbf_monitoring_machines(area_id=None, enabled_only=False):
    """Return Andon-registered machines with their MTBF inclusion flag.

    Area is derived through the existing machine -> line -> area relationship.
    The MTBF / MTTR pages intentionally do not expose line names.
    """
    sql = """
        SELECT m.id, m.name AS machine_name,
               l.id AS line_id, a.id AS area_id, a.name AS area_name,
               COALESCE(x.enabled, 0) AS mtbf_enabled
        FROM machines m
        JOIN `lines` l ON l.id=m.line_id
        JOIN areas a ON a.id=l.area_id
        LEFT JOIN mtbf_monitoring_machines x ON x.machine_id=m.id
        WHERE 1=1
    """
    params=[]
    if area_id:
        sql += " AND a.id=%s"; params.append(area_id)
    if enabled_only:
        sql += " AND COALESCE(x.enabled,0)=1"
    sql += " ORDER BY a.name, m.name"
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def set_mtbf_machine_enabled(machine_id, enabled, updated_by=None):
    now = datetime.now()
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO mtbf_monitoring_machines (machine_id, enabled, updated_by, updated_at)
            VALUES (%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE
                enabled=VALUES(enabled),
                updated_by=VALUES(updated_by),
                updated_at=VALUES(updated_at)
        """, (machine_id, 1 if enabled else 0, updated_by, now))
        return True


def get_mtbf_daily_record(machine_id, record_date):
    with get_cursor() as cur:
        cur.execute("""
            SELECT r.*, u.full_name AS entered_by_name
            FROM mtbf_daily_records r
            LEFT JOIN users u ON u.id=r.entered_by
            WHERE r.machine_id=%s AND r.record_date=%s
        """, (machine_id, record_date))
        return cur.fetchone()


def upsert_mtbf_daily_record(machine_id, record_date, failures, downtime_hours,
                             operating_hours, entered_by=None):
    failures = int(failures)
    downtime_hours = float(downtime_hours)
    operating_hours = float(operating_hours)
    if failures < 0:
        raise ValueError("No. of failures cannot be negative.")
    if downtime_hours < 0 or operating_hours < 0:
        raise ValueError("Downtime and operating time cannot be negative.")
    if downtime_hours > operating_hours + 1e-9:
        raise ValueError("Total downtime cannot be greater than operating time.")
    with get_cursor() as cur:
        cur.execute("SELECT enabled FROM mtbf_monitoring_machines WHERE machine_id=%s", (machine_id,))
        membership = cur.fetchone()
        if not membership or not membership.get("enabled"):
            raise ValueError("This machine is not enabled for MTBF / MTTR monitoring.")
        now = datetime.now()
        cur.execute("""
            INSERT INTO mtbf_daily_records
                (machine_id,record_date,failures,downtime_hours,operating_hours,entered_by,created_at,updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE
                failures=VALUES(failures),
                downtime_hours=VALUES(downtime_hours),
                operating_hours=VALUES(operating_hours),
                entered_by=VALUES(entered_by),
                updated_at=VALUES(updated_at)
        """, (machine_id, record_date, failures, downtime_hours, operating_hours,
              entered_by, now, now))
        return True


def list_mtbf_daily_records(area_id=None, date_from=None, date_to=None, machine_id=None):
    sql = """
        SELECT r.*, m.name AS machine_name, a.id AS area_id, a.name AS area_name,
               u.full_name AS entered_by_name
        FROM mtbf_daily_records r
        JOIN machines m ON m.id=r.machine_id
        JOIN `lines` l ON l.id=m.line_id
        JOIN areas a ON a.id=l.area_id
        LEFT JOIN users u ON u.id=r.entered_by
        JOIN mtbf_monitoring_machines mm ON mm.machine_id=r.machine_id AND mm.enabled=1
        WHERE 1=1
    """
    params=[]
    if area_id:
        sql += " AND a.id=%s"; params.append(area_id)
    if date_from:
        sql += " AND r.record_date>=%s"; params.append(date_from)
    if date_to:
        sql += " AND r.record_date<=%s"; params.append(date_to)
    if machine_id:
        sql += " AND r.machine_id=%s"; params.append(machine_id)
    sql += " ORDER BY r.record_date, a.name, m.name"
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def get_mtbf_monthly_history(machine_id, year, month):
    with get_cursor() as cur:
        cur.execute("""
            SELECT h.*, u.full_name AS entered_by_name
            FROM mtbf_monthly_history h
            LEFT JOIN users u ON u.id=h.entered_by
            WHERE h.machine_id=%s AND h.period_year=%s AND h.period_month=%s
        """, (machine_id, int(year), int(month)))
        return cur.fetchone()


def upsert_mtbf_monthly_history(machine_id, year, month, failures, downtime_hours,
                                operating_hours, entered_by=None):
    year = int(year); month = int(month); failures = int(failures)
    downtime_hours = float(downtime_hours); operating_hours = float(operating_hours)
    if not 1 <= month <= 12:
        raise ValueError("Month must be between 1 and 12.")
    if failures < 0:
        raise ValueError("No. of failures cannot be negative.")
    if downtime_hours < 0 or operating_hours < 0:
        raise ValueError("Downtime and operating time cannot be negative.")
    if downtime_hours > operating_hours + 1e-9:
        raise ValueError("Total downtime cannot be greater than operating time.")
    with get_cursor() as cur:
        cur.execute("SELECT enabled FROM mtbf_monitoring_machines WHERE machine_id=%s", (machine_id,))
        membership = cur.fetchone()
        if not membership or not membership.get("enabled"):
            raise ValueError("This machine is not enabled for MTBF / MTTR monitoring.")
        now = datetime.now()
        cur.execute("""
            INSERT INTO mtbf_monthly_history
                (machine_id,period_year,period_month,failures,downtime_hours,operating_hours,entered_by,created_at,updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE
                failures=VALUES(failures),
                downtime_hours=VALUES(downtime_hours),
                operating_hours=VALUES(operating_hours),
                entered_by=VALUES(entered_by),
                updated_at=VALUES(updated_at)
        """, (machine_id,year,month,failures,downtime_hours,operating_hours,entered_by,now,now))
        return True


def list_mtbf_monthly_history(area_id=None, year=None, month=None, machine_id=None):
    sql = """
        SELECT h.*, m.name AS machine_name, a.id AS area_id, a.name AS area_name,
               u.full_name AS entered_by_name
        FROM mtbf_monthly_history h
        JOIN machines m ON m.id=h.machine_id
        JOIN `lines` l ON l.id=m.line_id
        JOIN areas a ON a.id=l.area_id
        LEFT JOIN users u ON u.id=h.entered_by
        JOIN mtbf_monitoring_machines mm ON mm.machine_id=h.machine_id AND mm.enabled=1
        WHERE 1=1
    """
    params=[]
    if area_id:
        sql += " AND a.id=%s"; params.append(area_id)
    if year is not None:
        sql += " AND h.period_year=%s"; params.append(int(year))
    if month is not None:
        sql += " AND h.period_month=%s"; params.append(int(month))
    if machine_id:
        sql += " AND h.machine_id=%s"; params.append(machine_id)
    sql += " ORDER BY h.period_year, h.period_month, a.name, m.name"
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


# ---------------------------------------------------------------------------
# MTBF / MTTR email reporting settings + history
# ---------------------------------------------------------------------------

def get_mtbf_reporting_settings(area_id):
    with get_cursor() as cur:
        cur.execute("SELECT * FROM mtbf_reporting_settings WHERE area_id=%s", (area_id,))
        return cur.fetchone()


def list_mtbf_reporting_settings(enabled_only=False):
    sql = """
        SELECT r.*, a.name AS area_name
        FROM mtbf_reporting_settings r
        JOIN areas a ON a.id=r.area_id
    """
    if enabled_only:
        sql += " WHERE r.weekly_enabled=1"
    sql += " ORDER BY a.name"
    with get_cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def save_mtbf_reporting_settings(area_id, weekly_enabled, weekly_time,
                                 monthly_enabled, monthly_time, recipients,
                                 cc, updated_by=None):
    now = datetime.now()
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO mtbf_reporting_settings
                (area_id, weekly_enabled, weekly_time, monthly_enabled,
                 monthly_time, recipients, cc, updated_by, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE
                weekly_enabled=VALUES(weekly_enabled),
                weekly_time=VALUES(weekly_time),
                monthly_enabled=VALUES(monthly_enabled),
                monthly_time=VALUES(monthly_time),
                recipients=VALUES(recipients),
                cc=VALUES(cc),
                updated_by=VALUES(updated_by),
                updated_at=VALUES(updated_at)
        """, (area_id, 1 if weekly_enabled else 0, weekly_time,
              1 if monthly_enabled else 0, monthly_time,
              recipients or "", cc or "", updated_by, now))
        return True


def mark_mtbf_weekly_sent(area_id, report_date):
    with get_cursor() as cur:
        cur.execute("UPDATE mtbf_reporting_settings SET last_weekly_sent_date=%s WHERE area_id=%s",
                    (report_date, area_id))


def mark_mtbf_monthly_sent(area_id, period_key):
    with get_cursor() as cur:
        cur.execute("UPDATE mtbf_reporting_settings SET last_monthly_sent_period=%s WHERE area_id=%s",
                    (period_key, area_id))


def log_mtbf_reporting(area_id, report_type, report_period, provider, subject,
                       recipients, status, message=""):
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO mtbf_reporting_log
                (area_id, report_type, report_period, provider, subject,
                 recipients, status, message, sent_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (area_id, report_type, report_period, provider, subject,
              recipients, status, message or "", datetime.now()))


def recent_mtbf_reporting_logs(area_id=None, limit=100):
    sql = """
        SELECT r.*, a.name AS area_name
        FROM mtbf_reporting_log r
        LEFT JOIN areas a ON a.id=r.area_id
        WHERE 1=1
    """
    params=[]
    if area_id:
        sql += " AND r.area_id=%s"; params.append(area_id)
    sql += " ORDER BY r.sent_at DESC, r.id DESC LIMIT %s"; params.append(int(limit))
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


# ---------------------------------------------------------------------------
# Andon machine / downtime functions
# ---------------------------------------------------------------------------

def list_machines(line_id=None, include_system=False):
    """List selectable production machines; system process machines are hidden by default."""
    with get_cursor() as cur:
        system_filter = "" if include_system else " AND COALESCE(is_system_generated,0)=0"
        if line_id:
            cur.execute(
                "SELECT * FROM machines WHERE line_id=%s" + system_filter + " ORDER BY name",
                (line_id,),
            )
        else:
            cur.execute("""
                SELECT m.*, l.name AS line_name, a.name AS area_name
                FROM machines m
                JOIN `lines` l ON l.id=m.line_id
                JOIN areas a ON a.id=l.area_id
                WHERE 1=1
            """ + system_filter + " ORDER BY a.name, l.name, m.name")
        return cur.fetchall()


def create_machine(line_id, name):
    with get_cursor() as cur:
        cur.execute("INSERT INTO machines (line_id, name) VALUES (%s, %s)", (line_id, name))


def update_machine(machine_id, name):
    with get_cursor() as cur:
        cur.execute("UPDATE machines SET name=%s WHERE id=%s", (name, machine_id))


def delete_machine(machine_id):
    with get_cursor() as cur:
        cur.execute("DELETE FROM machines WHERE id=%s", (machine_id,))


def get_active_lines(area_id, on_date=None):
    return get_active_lines_today(area_id, on_date)


def set_active_lines(area_id, line_ids, activated_by, on_date=None):
    return set_active_lines_today(area_id, line_ids, activated_by, on_date)


def raise_alarm(area_id, line_id, machine_id, reported_by):
    now = datetime.now()
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO downtime_events
                (area_id, line_id, machine_id, stage, reported_by, reported_at)
            VALUES (%s, %s, %s, 'open', %s, %s)
        """, (area_id, line_id, machine_id, reported_by, now))
        return cur.lastrowid


def get_event(event_id):
    with get_cursor() as cur:
        cur.execute("""
            SELECT e.*, a.name AS area_name, l.name AS line_name, m.name AS machine_name,
                   ur.full_name AS reported_by_name,
                   ut.full_name AS technician_name,
                   ue.full_name AS engineer_name,
                   um.full_name AS manager_name
            FROM downtime_events e
            JOIN areas a ON a.id=e.area_id
            JOIN `lines` l ON l.id=e.line_id
            JOIN machines m ON m.id=e.machine_id
            LEFT JOIN users ur ON ur.id=e.reported_by
            LEFT JOIN users ut ON ut.id=e.technician_id
            LEFT JOIN users ue ON ue.id=e.engineer_id
            LEFT JOIN users um ON um.id=e.manager_id
            WHERE e.id=%s
        """, (event_id,))
        return cur.fetchone()


def list_events(area_id=None, stage=None, line_id=None, machine_id=None,
                date_from=None, date_to=None, limit=500):
    q = """
        SELECT e.*, a.name AS area_name, l.name AS line_name, m.name AS machine_name,
               ur.full_name AS reported_by_name, ut.full_name AS technician_name
        FROM downtime_events e
        JOIN areas a ON a.id=e.area_id
        JOIN `lines` l ON l.id=e.line_id
        JOIN machines m ON m.id=e.machine_id
        LEFT JOIN users ur ON ur.id=e.reported_by
        LEFT JOIN users ut ON ut.id=e.technician_id
        WHERE 1=1
    """
    params=[]
    if area_id:
        q += " AND e.area_id=%s"; params.append(area_id)
    if stage:
        if isinstance(stage,(list,tuple)):
            q += f" AND e.stage IN ({','.join(['%s']*len(stage))})"; params.extend(stage)
        else:
            q += " AND e.stage=%s"; params.append(stage)
    if line_id:
        q += " AND e.line_id=%s"; params.append(line_id)
    if machine_id:
        q += " AND e.machine_id=%s"; params.append(machine_id)
    if date_from:
        q += " AND e.reported_at >= %s"; params.append(date_from)
    if date_to:
        q += " AND e.reported_at <= %s"; params.append(date_to)
    q += " ORDER BY e.reported_at DESC LIMIT %s"; params.append(limit)
    with get_cursor() as cur:
        cur.execute(q, params)
        return cur.fetchall()


def list_system_generated_downtime_for_report(area_id=None, start_at=None, end_at=None, limit=5000):
    """Fetch setup-overrun intervals with the plan/model that caused them.

    First Board overrun begins before formal production starts, so resolving a
    model using only the event timestamp can incorrectly attribute it to the
    previous model. The unique auto_source/auto_source_id relationship is the
    authoritative source: first_board -> production_plans.id; changeover ->
    changeovers.id (prefer its target plan, then source plan).
    """
    if not start_at or not end_at or end_at <= start_at:
        return []
    sql = """SELECT e.*, a.name AS area_name, l.name AS line_name,
                    m.name AS machine_name,
                    ur.full_name AS reported_by_name, ut.full_name AS technician_name,
                    event_model.id AS attributed_model_id,
                    event_model.name AS attributed_model_name
             FROM downtime_events e
             JOIN areas a ON a.id=e.area_id
             JOIN `lines` l ON l.id=e.line_id
             JOIN machines m ON m.id=e.machine_id
             LEFT JOIN users ur ON ur.id=e.reported_by
             LEFT JOIN users ut ON ut.id=e.technician_id
             LEFT JOIN production_plans fb_plan
                    ON e.auto_source='first_board' AND fb_plan.id=e.auto_source_id
             LEFT JOIN changeovers co
                    ON e.auto_source='changeover' AND co.id=e.auto_source_id
             LEFT JOIN production_plans co_to_plan ON co_to_plan.id=co.to_plan_id
             LEFT JOIN production_plans co_from_plan ON co_from_plan.id=co.from_plan_id
             LEFT JOIN models event_model
                    ON event_model.id=COALESCE(fb_plan.model_id,
                                               co_to_plan.model_id,
                                               co_from_plan.model_id)
             WHERE e.system_generated=1
               AND e.auto_source IN ('first_board','changeover')
               AND e.reported_at < %s
               AND COALESCE(e.stop_at, e.reported_at) > %s"""
    params = [end_at, start_at]
    if area_id:
        sql += " AND e.area_id=%s"
        params.append(int(area_id))
    sql += " ORDER BY e.reported_at DESC LIMIT %s"
    params.append(int(limit))
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def list_manual_downtime_reports_overlapping(line_id, start_at, end_at, limit=5000):
    """Return manual Official Downtime Reports whose intervals overlap [start_at, end_at).

    A manual downtime report is tied to a machine (and its owning line). As soon
    as it is submitted (``approval_status='pending'``) and after Engineer
    approval (``approval_status='approved'``), its [reported_at, repair_end_at)
    interval is deducted from Availability for that machine's running line.
    Rejected reports, Andon-sourced copies (already present in downtime_events),
    and midnight-placeholder legacy imports are excluded.
    """
    if not line_id or end_at <= start_at:
        return []
    with get_cursor() as cur:
        cur.execute("""
            SELECT
                CONCAT('DR-', r.id) AS id,
                r.id AS official_report_id,
                COALESCE(l.area_id, r.area_id) AS area_id,
                COALESCE(m.line_id, r.line_id) AS line_id,
                r.machine_id,
                a.name AS area_name,
                l.name AS line_name,
                m.name AS machine_name,
                r.reported_at,
                COALESCE(r.repair_start_at, r.time_responded, r.reported_at) AS start_at,
                r.repair_end_at AS stop_at,
                r.downtime_details,
                r.action_taken,
                r.reported_by_name,
                r.technician_name,
                r.approval_status AS stage,
                0 AS system_generated,
                NULL AS auto_source,
                'manual' AS source_type
            FROM official_downtime_reports r
            JOIN machines m ON m.id = r.machine_id
            JOIN `lines` l ON l.id = COALESCE(m.line_id, r.line_id)
            JOIN areas a ON a.id = l.area_id
            WHERE (r.line_id = %s OR m.line_id = %s)
              AND r.source_type = 'manual'
              AND r.approval_status IN ('pending', 'approved')
              AND r.reported_at < %s
              AND r.repair_end_at > %s
            ORDER BY r.reported_at DESC
            LIMIT %s
        """, (line_id, line_id, end_at, start_at, limit))
        return cur.fetchall()


def list_events_overlapping(line_id, start_at, end_at, limit=5000, include_manual_reports=True):
    """Return downtime events whose intervals overlap [start_at, end_at).

    Unlike list_events(date_from=...), this includes an event that began
    before the requested window but remained open or stopped inside it. OEE
    production-time calculations need interval overlap, not start-time-only
    filtering.

    Starting v174, manual Official Downtime Reports whose machine belongs to
    ``line_id`` are also included so Availability automatically deducts manual
    downtime for that running line (with overlap merging handled downstream).
    """
    if not line_id or end_at <= start_at:
        return []
    with get_cursor() as cur:
        cur.execute("""            SELECT e.*, a.name AS area_name, l.name AS line_name, m.name AS machine_name,
                   ur.full_name AS reported_by_name, ut.full_name AS technician_name,
                   'andon' AS source_type
            FROM downtime_events e
            JOIN machines m ON m.id=e.machine_id
            JOIN `lines` l ON l.id=COALESCE(e.line_id, m.line_id)
            JOIN areas a ON a.id=l.area_id
            LEFT JOIN users ur ON ur.id=e.reported_by
            LEFT JOIN users ut ON ut.id=e.technician_id
            WHERE (e.line_id=%s OR m.line_id=%s)
              AND e.reported_at < %s
              AND COALESCE(e.stop_at, %s) > %s
            ORDER BY e.reported_at DESC
            LIMIT %s
        """, (line_id, line_id, end_at, end_at, start_at, limit))
        rows = list(cur.fetchall() or [])
    if include_manual_reports:
        manual_rows = list_manual_downtime_reports_overlapping(
            line_id, start_at, end_at, limit=limit
        )
        if manual_rows:
            rows.extend(manual_rows)
            rows.sort(
                key=lambda item: item.get("reported_at") or datetime.min,
                reverse=True,
            )
            if limit and len(rows) > int(limit):
                rows = rows[:int(limit)]
    return rows


def cancel_alarm_calloff(event_id):
    """Call off an unstarted alarm without creating a downtime record.

    Only an event still in the initial ``open`` stage can be called off.
    Once a technician has started troubleshooting, the event is a real
    downtime record and must continue through the normal workflow.
    """
    with get_cursor() as cur:
        cur.execute("DELETE FROM downtime_events WHERE id=%s AND stage='open'", (event_id,))
        return cur.rowcount > 0


def start_downtime(event_id, technician_id):
    with get_cursor() as cur:
        cur.execute("""UPDATE downtime_events
                       SET stage='in_progress', technician_id=%s, start_at=%s
                       WHERE id=%s AND stage='open'""",
                    (technician_id, datetime.now(), event_id))


def stop_downtime(event_id):
    with get_cursor() as cur:
        cur.execute("""UPDATE downtime_events SET stage='stopped', stop_at=%s
                       WHERE id=%s AND stage='in_progress'""",
                    (datetime.now(), event_id))


def save_report_details(event_id, downtime_details, action_taken):
    with get_cursor() as cur:
        cur.execute("""UPDATE downtime_events
                       SET downtime_details=%s, action_taken=%s
                       WHERE id=%s""",
                    (downtime_details, action_taken, event_id))


def update_downtime_record(event_id, downtime_details, action_taken):
    """Edit technician-entered details before Engineer approval only.

    Once an event is approved and copied to the Official Register, Technician
    edits are locked so its raw and official records cannot diverge.
    """
    with get_cursor() as cur:
        cur.execute("""UPDATE downtime_events
                       SET downtime_details=%s, action_taken=%s
                       WHERE id=%s AND stage<>'approved'""",
                    (downtime_details, action_taken, event_id))
        return cur.rowcount > 0


def delete_downtime_record(event_id):
    """Delete a Technician record only before official approval.

    Active troubleshooting and Engineer-approved records are protected. A
    linked Official Register row also blocks deletion of its Raw Andon source.
    """
    with get_cursor() as cur:
        cur.execute("""DELETE FROM downtime_events
                       WHERE id=%s AND stage NOT IN ('in_progress','approved')
                         AND NOT EXISTS (
                             SELECT 1 FROM official_downtime_reports r
                             WHERE r.source_event_id=downtime_events.id
                         )""", (event_id,))
        return cur.rowcount > 0


def leader_sign(event_id, leader_id, leader_name):
    with get_cursor() as cur:
        cur.execute("""UPDATE downtime_events
                       SET stage='leader_signed', leader_signed_by=%s,
                           leader_signed_name=%s, leader_signed_at=%s
                       WHERE id=%s AND stage='stopped'""",
                    (leader_id, leader_name, datetime.now(), event_id))


def send_to_engineer(event_id, include_in_official=False):
    """Finalize a Leader-signed Andon record using its official-review flag.

    Selected records enter Engineer Review and may become official after
    Engineer approval. Unselected records close as raw Andon data only.
    """
    include_flag = 1 if include_in_official else 0
    with get_cursor() as cur:
        cur.execute("""UPDATE downtime_events
                       SET stage=CASE WHEN %s=1 THEN 'engineer_review' ELSE 'raw_closed' END,
                           engineer_status=CASE WHEN %s=1 THEN 'pending' ELSE NULL END,
                           include_in_official=%s, engineer_id=NULL,
                           engineer_comment=NULL, engineer_at=NULL
                       WHERE id=%s AND stage='leader_signed'""",
                    (include_flag, include_flag, include_flag, event_id))
        return cur.rowcount > 0


def request_raw_andon_official_review(event_id):
    """Move a completed Raw Andon event into Engineer Review on request.

    If approved, engineer_decide() also creates the linked Official Register
    row. Only completed raw-closed events with stop time and details qualify.
    """
    with get_conn() as conn:
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("""SELECT id, stage, reported_at, start_at, stop_at, downtime_details, system_generated
                               FROM downtime_events
                               WHERE id=%s FOR UPDATE""", (int(event_id),))
                event = cur.fetchone()
                if (not event or event.get("stage") != "raw_closed"
                        or event.get("system_generated")
                        or not event.get("reported_at")
                        or not event.get("start_at")
                        or not event.get("stop_at")
                        or event["stop_at"] < event["start_at"]
                        or event["stop_at"] <= event["reported_at"]
                        or not (event.get("downtime_details") or "").strip()):
                    conn.rollback()
                    return False

                cur.execute("""SELECT id FROM official_downtime_reports
                               WHERE source_event_id=%s LIMIT 1""", (int(event_id),))
                if cur.fetchone():
                    conn.rollback()
                    return False

                cur.execute("""UPDATE downtime_events
                               SET stage='engineer_review', include_in_official=1,
                                   engineer_status='pending', engineer_id=NULL,
                                   engineer_comment=NULL, engineer_at=NULL
                               WHERE id=%s AND stage='raw_closed'
                                 AND COALESCE(system_generated,0)=0
                                 AND reported_at IS NOT NULL AND start_at IS NOT NULL AND stop_at IS NOT NULL
                                 AND stop_at>=start_at AND stop_at>reported_at
                                 AND COALESCE(downtime_details,'')<>''""",
                            (int(event_id),))
                if cur.rowcount != 1:
                    conn.rollback()
                    return False
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def engineer_decide(event_id, engineer_id, approve, comment):
    """Approve/reject a technician-selected Andon downtime event.

    When the Technician selected "include in official", Engineer approval
    creates (or safely reconciles) one linked source_type='andon' record in
    official_downtime_reports. The source downtime_events row is retained, so
    the same event remains visible in Raw Andon Logs as well as the Official
    Downtime Register. Both writes are committed atomically.

    Rejection keeps the event in Engineer Review for Technician correction and
    does not create an Official Register row.
    """
    now = datetime.now()
    event_id = int(event_id)
    engineer_id = int(engineer_id)
    with get_conn() as conn:
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("""SELECT e.*,
                                      COALESCE(NULLIF(ur.full_name,''), ur.username) AS reported_by_display,
                                      COALESCE(NULLIF(ut.full_name,''), ut.username) AS technician_display
                               FROM downtime_events e
                               LEFT JOIN users ur ON ur.id=e.reported_by
                               LEFT JOIN users ut ON ut.id=e.technician_id
                               WHERE e.id=%s FOR UPDATE""", (event_id,))
                event = cur.fetchone()
                if (not event or event.get("stage") != "engineer_review"
                        or event.get("engineer_status") != "pending"
                        or not bool(event.get("include_in_official"))):
                    conn.rollback()
                    return False

                if approve:
                    # An official Andon record must have a complete technician
                    # repair interval and a description. Do not publish partial
                    # or empty reports as official records.
                    details = (event.get("downtime_details") or "").strip()
                    if not event.get("reported_at") or not event.get("start_at") or not event.get("stop_at") or not details:
                        conn.rollback()
                        return False
                    if event["stop_at"] <= event["reported_at"] or event["stop_at"] < event["start_at"]:
                        conn.rollback()
                        return False

                    # source_event_id is UNIQUE. Lock/check it before inserting so
                    # retries cannot duplicate an approved event in the register.
                    cur.execute("""SELECT id FROM official_downtime_reports
                                   WHERE source_event_id=%s LIMIT 1 FOR UPDATE""", (event_id,))
                    existing_official = cur.fetchone()
                    if existing_official:
                        cur.execute("""UPDATE official_downtime_reports
                                       SET source_type='andon', approval_status='approved',
                                           engineer_id=%s, engineer_comment=%s, engineer_at=%s,
                                           updated_at=%s
                                       WHERE id=%s AND source_event_id=%s""",
                                    (engineer_id, comment or None, now, now,
                                     existing_official["id"], event_id))
                    else:
                        cur.execute("""INSERT INTO official_downtime_reports
                                       (area_id, line_id, machine_id, source_type, source_event_id,
                                        reported_at, reported_by_name, leader_name,
                                        time_responded, repair_start_at, repair_end_at,
                                        downtime_details, action_taken, technician_name,
                                        created_by, engineer_id, approval_status,
                                        engineer_comment, engineer_at, created_at, updated_at)
                                       VALUES
                                       (%s, %s, %s, 'andon', %s,
                                        %s, %s, %s,
                                        %s, %s, %s,
                                        %s, %s, %s,
                                        %s, %s, 'approved',
                                        %s, %s, %s, %s)""",
                                    (event["area_id"], event["line_id"], event["machine_id"], event_id,
                                     event["reported_at"], event.get("reported_by_display"),
                                     event.get("leader_signed_name"), event["start_at"],
                                     event["start_at"], event["stop_at"], details,
                                     event.get("action_taken"), event.get("technician_display"),
                                     event.get("technician_id") or event.get("reported_by"),
                                     engineer_id, comment or None, now, now, now))

                    cur.execute("""UPDATE downtime_events
                                   SET engineer_id=%s, engineer_status='confirmed',
                                       engineer_comment=%s, engineer_at=%s, stage='approved'
                                   WHERE id=%s AND stage='engineer_review'
                                     AND engineer_status='pending' AND include_in_official=1""",
                                (engineer_id, comment or None, now, event_id))
                else:
                    if not (comment or "").strip():
                        conn.rollback()
                        return False
                    cur.execute("""UPDATE downtime_events
                                   SET engineer_id=%s, engineer_status='rejected',
                                       engineer_comment=%s, engineer_at=%s,
                                       stage='engineer_review'
                                   WHERE id=%s AND stage='engineer_review'
                                     AND engineer_status='pending' AND include_in_official=1""",
                                (engineer_id, comment.strip(), now, event_id))

                if cur.rowcount != 1:
                    conn.rollback()
                    return False
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def resend_to_engineer(event_id):
    with get_cursor() as cur:
        cur.execute("""UPDATE downtime_events
                       SET engineer_status='pending', engineer_comment=NULL
                       WHERE id=%s AND stage='engineer_review' AND include_in_official=1""", (event_id,))


def create_manual_downtime_report(area_id, line_id, machine_id, reported_at,
                                  time_responded, repair_end_at, downtime_details,
                                  action_taken, reported_by_name, created_by,
                                  leader_name=None):
    """Create a manual official-downtime submission, pending Engineer approval."""
    if not reported_at or not repair_end_at or not downtime_details:
        raise ValueError("Reported time, repair end time, and downtime details are required.")
    if repair_end_at <= reported_at:
        raise ValueError("Repair end time must be later than the reported downtime time.")
    if time_responded is None:
        raise ValueError("Time responded is required to calculate repair time.")
    if time_responded < reported_at or time_responded > repair_end_at:
        raise ValueError("Time responded must be between reported time and repair end time.")
    now = datetime.now()
    with get_cursor() as cur:
        # The technician is always the account that created the report.
        # Do not accept a manually typed technician name from the page.
        cur.execute(
            "SELECT COALESCE(NULLIF(full_name, ''), username) AS account_name "
            "FROM users WHERE id=%s",
            (created_by,),
        )
        account = cur.fetchone()
        if not account or not account.get("account_name"):
            raise ValueError("The logged-in account could not be resolved. Please log in again.")
        technician_name = account["account_name"]

        # Resolve authoritative line_id/area_id from the selected machine so the
        # manual downtime report always binds cleanly to the machine's running line.
        resolved_line_id = line_id
        resolved_area_id = area_id
        if machine_id:
            cur.execute(
                "SELECT m.line_id, l.area_id FROM machines m "
                "JOIN `lines` l ON l.id = m.line_id WHERE m.id = %s",
                (machine_id,),
            )
            machine_owner = cur.fetchone()
            if machine_owner:
                resolved_line_id = machine_owner.get("line_id") or resolved_line_id
                resolved_area_id = machine_owner.get("area_id") or resolved_area_id

        cur.execute("""
            INSERT INTO official_downtime_reports
                (area_id, line_id, machine_id, source_type, source_event_id,
                 reported_at, reported_by_name, leader_name, time_responded, repair_start_at,
                 repair_end_at, downtime_details, action_taken, technician_name,
                 created_by, approval_status, created_at, updated_at)
            VALUES (%s,%s,%s,'manual',NULL,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s,%s)
        """, (resolved_area_id, resolved_line_id, machine_id, reported_at, reported_by_name, leader_name,
              time_responded, time_responded, repair_end_at, downtime_details,
              action_taken or None, technician_name, created_by, now, now))
        return cur.lastrowid


def list_official_downtime_records(area_id=None, approval_status=None, source_type=None,
                                    date_from=None, date_to=None, limit=5000):
    sql = """
        SELECT r.*, a.name AS area_name, l.name AS line_name, m.name AS machine_name,
               uc.full_name AS created_by_full_name, ue.full_name AS engineer_name
        FROM official_downtime_reports r
        JOIN areas a ON a.id=r.area_id
        JOIN `lines` l ON l.id=r.line_id
        JOIN machines m ON m.id=r.machine_id
        LEFT JOIN users uc ON uc.id=r.created_by
        LEFT JOIN users ue ON ue.id=r.engineer_id
        WHERE 1=1
    """
    params=[]
    if area_id:
        sql += " AND r.area_id=%s"; params.append(int(area_id))
    if approval_status:
        if isinstance(approval_status, (list, tuple)):
            sql += f" AND r.approval_status IN ({','.join(['%s']*len(approval_status))})"
            params.extend(approval_status)
        else:
            sql += " AND r.approval_status=%s"; params.append(approval_status)
    if source_type:
        if isinstance(source_type, (list, tuple)):
            if source_type:
                sql += f" AND r.source_type IN ({','.join(['%s']*len(source_type))})"
                params.extend(source_type)
        else:
            sql += " AND r.source_type=%s"; params.append(source_type)
    if date_from:
        sql += " AND r.reported_at >= %s"; params.append(date_from)
    if date_to:
        sql += " AND r.reported_at <= %s"; params.append(date_to)
    sql += " ORDER BY r.reported_at DESC, r.id DESC LIMIT %s"; params.append(int(limit))
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def get_official_downtime_record(record_id):
    # Query by ID directly so area-scoped callers do not need to retrieve all records.
    with get_cursor() as cur:
        cur.execute("""SELECT r.*, a.name AS area_name, l.name AS line_name,
                              m.name AS machine_name, uc.full_name AS created_by_full_name,
                              ue.full_name AS engineer_name
                       FROM official_downtime_reports r
                       JOIN areas a ON a.id=r.area_id
                       JOIN `lines` l ON l.id=r.line_id
                       JOIN machines m ON m.id=r.machine_id
                       LEFT JOIN users uc ON uc.id=r.created_by
                       LEFT JOIN users ue ON ue.id=r.engineer_id
                       WHERE r.id=%s""", (record_id,))
        return cur.fetchone()


def decide_manual_downtime_report(record_id, engineer_id, approve, comment=None):
    status = "approved" if approve else "rejected"
    with get_cursor() as cur:
        cur.execute("""UPDATE official_downtime_reports
                       SET approval_status=%s, engineer_id=%s, engineer_comment=%s,
                           engineer_at=%s, updated_at=%s
                       WHERE id=%s AND source_type='manual' AND approval_status='pending'""",
                    (status, engineer_id, comment, datetime.now(), datetime.now(), record_id))
        return cur.rowcount > 0


def update_manual_downtime_report(record_id, reported_at, time_responded, repair_end_at,
                                  downtime_details, action_taken, leader_name=None):
    if not str(downtime_details or "").strip():
        raise ValueError("Downtime details are required.")
    if repair_end_at <= reported_at:
        raise ValueError("Repair end time must be later than the reported downtime time.")
    if time_responded is None:
        raise ValueError("Time responded is required to calculate repair time.")
    if time_responded < reported_at or time_responded > repair_end_at:
        raise ValueError("Time responded must be between reported time and repair end time.")
    with get_cursor() as cur:
        cur.execute("""UPDATE official_downtime_reports AS r
                       LEFT JOIN users AS u ON u.id=r.created_by
                       SET r.reported_at=%s, r.time_responded=%s, r.repair_start_at=%s,
                           r.repair_end_at=%s, r.downtime_details=%s, r.action_taken=%s,
                           r.technician_name=COALESCE(NULLIF(u.full_name, ''), u.username, r.technician_name),
                           r.leader_name=%s, r.approval_status='pending',
                           r.engineer_id=NULL, r.engineer_comment=NULL, r.engineer_at=NULL,
                           r.updated_at=%s
                       WHERE r.id=%s AND r.source_type='manual' AND r.approval_status IN ('pending','rejected')""",
                    (reported_at, time_responded, time_responded, repair_end_at,
                     downtime_details, action_taken or None, leader_name or None,
                     datetime.now(), record_id))
        return cur.rowcount > 0


def delete_manual_downtime_report(record_id):
    with get_cursor() as cur:
        cur.execute("DELETE FROM official_downtime_reports WHERE id=%s AND source_type='manual' AND approval_status IN ('pending','rejected')",
                    (record_id,))
        return cur.rowcount > 0


def list_existing_legacy_import_keys(import_keys):
    """Return import keys already present; used to preview duplicates before import."""
    keys = [str(k) for k in (import_keys or []) if k]
    if not keys:
        return set()
    existing = set()
    with get_cursor() as cur:
        for start in range(0, len(keys), 500):
            chunk = keys[start:start + 500]
            placeholders = ",".join(["%s"] * len(chunk))
            cur.execute(
                f"SELECT legacy_import_key FROM official_downtime_reports "
                f"WHERE legacy_import_key IN ({placeholders})", chunk
            )
            existing.update(row["legacy_import_key"] for row in cur.fetchall())
    return existing


def import_legacy_downtime_records(records, created_by):
    """Import historical workbook rows atomically as explicitly labeled legacy records.

    Legacy workbooks contain a date and total repair minutes, but not time-of-day
    or response timestamps. We store date-only midnight placeholders and preserve
    the supplied duration exactly; the 'legacy_imported' status is not an
    Engineer approval. A unique import key makes repeated uploads idempotent.
    """
    from datetime import timedelta, time

    prepared = list(records or [])
    if not prepared:
        return {"inserted": 0, "duplicates": 0}
    now = datetime.now()
    inserted = 0
    conn = get_pool().connection()
    cur = conn.cursor()
    try:
        conn.begin()
        for item in prepared:
            record_date = item.get("record_date")
            minutes = float(item.get("repair_minutes") or 0)
            details = str(item.get("downtime_details") or "").strip()
            if not record_date or minutes <= 0 or not details:
                raise ValueError("Each legacy record requires a date, positive repair minutes, and downtime details.")
            if not item.get("area_id") or not item.get("line_id") or not item.get("machine_id"):
                raise ValueError("Every legacy record must be mapped to an existing Area, Line, and Machine.")
            reported_at = datetime.combine(record_date, time.min)
            repair_start_at = reported_at
            repair_end_at = reported_at + timedelta(minutes=minutes)
            cur.execute("""
                INSERT IGNORE INTO official_downtime_reports
                    (area_id,line_id,machine_id,source_type,source_event_id,reported_at,
                     reported_by_name,leader_name,time_responded,repair_start_at,repair_end_at,
                     downtime_details,action_taken,technician_name,created_by,engineer_id,
                     approval_status,engineer_comment,engineer_at,legacy_import_key,source_file_name,
                     legacy_machine_name,legacy_section,legacy_source_sheet,legacy_source_row,
                     legacy_area_name,legacy_month,legacy_remarks,created_at,updated_at)
                VALUES (%s,%s,%s,'legacy',NULL,%s,'Legacy Data Import',NULL,NULL,%s,%s,
                        %s,%s,%s,%s,NULL,'legacy_imported',%s,NULL,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (
                int(item["area_id"]), int(item["line_id"]), int(item["machine_id"]),
                reported_at, repair_start_at, repair_end_at, details,
                (str(item.get("action_taken") or "").strip() or None),
                (str(item.get("technician_name") or "").strip() or None),
                int(created_by),
                "Imported from legacy workbook; original time-of-day and response timestamp were not recorded.",
                str(item["legacy_import_key"]),
                str(item.get("source_file_name") or "")[:255] or None,
                str(item.get("machine_name") or "")[:120] or None,
                str(item.get("section") or "")[:80] or None,
                str(item.get("source_sheet") or "")[:80] or None,
                int(item.get("source_row") or 0) or None,
                str(item.get("source_area") or "")[:120] or None,
                str(item.get("legacy_month") or "")[:20] or None,
                str(item.get("remarks") or "") or None,
                now, now,
            ))
            if cur.rowcount > 0:
                inserted += 1
        conn.commit()
        return {"inserted": inserted, "duplicates": len(prepared) - inserted}
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def count_andon_official_downtime_records(area_id=None, date_from=None, date_to=None):
    """Count orphaned, unapproved legacy Andon copies (not linked approved rows)."""
    sql = ("SELECT COUNT(*) AS total FROM official_downtime_reports "
           "WHERE source_type='andon' AND source_event_id IS NULL "
           "AND approval_status<>'approved'")
    params = []
    if area_id:
        sql += " AND area_id=%s"
        params.append(int(area_id))
    if date_from:
        sql += " AND reported_at >= %s"
        params.append(date_from)
    if date_to:
        sql += " AND reported_at <= %s"
        params.append(date_to)
    with get_cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone() or {}
        return int(row.get("total") or 0)


def admin_delete_andon_official_downtime_records(area_id=None, date_from=None, date_to=None):
    """Delete only orphaned, unapproved legacy Andon copies.

    Approved rows linked to a Raw Andon source event are valid Official Register
    entries and are deliberately protected. Raw events and manual reports are
    never deleted here.
    """
    where = ["source_type='andon'", "source_event_id IS NULL", "approval_status<>'approved'"]
    params = []
    if area_id:
        where.append("area_id=%s")
        params.append(int(area_id))
    if date_from:
        where.append("reported_at >= %s")
        params.append(date_from)
    if date_to:
        where.append("reported_at <= %s")
        params.append(date_to)
    with get_conn() as conn:
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM official_downtime_reports WHERE " + " AND ".join(where),
                    params,
                )
                deleted = int(cur.rowcount or 0)
            conn.commit()
            return deleted
        except Exception:
            conn.rollback()
            raise


def admin_delete_official_downtime_record(record_id):
    """Delete one Official Register row without deleting its Raw Andon source.

    When the row is linked to an approved Andon event, clear that event's
    include_in_official flag in the same transaction. This marks the deliberate
    Admin removal and prevents the idempotent historical backfill from
    recreating the Official row at the next application startup. The raw event
    remains retained and its Engineer approval audit fields are preserved.
    """
    record_id = int(record_id)
    with get_conn() as conn:
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute("""SELECT source_event_id FROM official_downtime_reports
                               WHERE id=%s FOR UPDATE""", (record_id,))
                record = cur.fetchone()
                if not record:
                    conn.rollback()
                    return False
                source_event_id = record.get("source_event_id")
                cur.execute("DELETE FROM official_downtime_reports WHERE id=%s", (record_id,))
                if cur.rowcount != 1:
                    conn.rollback()
                    return False
                if source_event_id:
                    cur.execute("""UPDATE downtime_events
                                   SET include_in_official=0
                                   WHERE id=%s AND stage='approved'
                                     AND engineer_status='confirmed'""",
                                (int(source_event_id),))
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def admin_delete_raw_downtime_event(event_id, allow_in_progress=False):
    """Permanently delete a raw Andon event.

    Active troubleshooting events are protected by default. Admin UI must
    require an additional explicit acknowledgement before passing
    ``allow_in_progress=True``. If the event was selected for the official
    register, the official row is retained and its source_event_id is set to
    NULL by the database foreign-key rule (ON DELETE SET NULL).
    """
    with get_cursor() as cur:
        if allow_in_progress:
            cur.execute("DELETE FROM downtime_events WHERE id=%s", (int(event_id),))
        else:
            cur.execute(
                "DELETE FROM downtime_events WHERE id=%s AND stage<>'in_progress'",
                (int(event_id),),
            )
        return cur.rowcount > 0


def get_downtime_reporting_settings(area_id):
    with get_cursor() as cur:
        cur.execute("SELECT * FROM downtime_reporting_settings WHERE area_id=%s", (int(area_id),))
        return cur.fetchone()


def list_downtime_reporting_settings(enabled_only=False):
    sql = "SELECT s.*, a.name AS area_name FROM downtime_reporting_settings s JOIN areas a ON a.id=s.area_id"
    if enabled_only:
        sql += " WHERE s.weekly_enabled=1 OR s.monthly_enabled=1"
    sql += " ORDER BY a.name"
    with get_cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def save_downtime_reporting_settings(area_id, weekly_enabled, weekly_time, monthly_enabled,
                                    monthly_time, recipients, cc, updated_by=None, weekly_day=4):
    """Save the cumulative downtime email settings.

    weekly_day follows Python weekday numbering: Monday=0 through Friday=4.
    Friday remains the default for existing callers and pre-v122 installations.
    """
    try:
        weekly_day = int(weekly_day)
    except (TypeError, ValueError):
        weekly_day = 4
    if weekly_day < 0 or weekly_day > 4:
        weekly_day = 4
    now = datetime.now()
    with get_cursor() as cur:
        cur.execute("""INSERT INTO downtime_reporting_settings
            (area_id, weekly_enabled, weekly_time, weekly_day, monthly_enabled, monthly_time,
             recipients, cc, updated_by, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE weekly_enabled=VALUES(weekly_enabled),
              weekly_time=VALUES(weekly_time), weekly_day=VALUES(weekly_day),
              monthly_enabled=VALUES(monthly_enabled), monthly_time=VALUES(monthly_time),
              recipients=VALUES(recipients), cc=VALUES(cc),
              updated_by=VALUES(updated_by), updated_at=VALUES(updated_at)""",
            (int(area_id), int(bool(weekly_enabled)), weekly_time, weekly_day,
             int(bool(monthly_enabled)), monthly_time, recipients or "", cc or "", updated_by, now))
    return True


def mark_downtime_weekly_sent(area_id, report_date):
    with get_cursor() as cur:
        cur.execute("UPDATE downtime_reporting_settings SET last_weekly_sent_date=%s WHERE area_id=%s",
                    (report_date, int(area_id)))


def mark_downtime_monthly_sent(area_id, period_key):
    with get_cursor() as cur:
        cur.execute("UPDATE downtime_reporting_settings SET last_monthly_sent_period=%s WHERE area_id=%s",
                    (period_key, int(area_id)))


def log_downtime_reporting(area_id, report_type, report_period, provider, subject,
                           recipients, status, message=""):
    with get_cursor() as cur:
        cur.execute("""INSERT INTO downtime_reporting_log
            (area_id, report_type, report_period, provider, subject, recipients, status, message, sent_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (area_id, report_type, report_period, provider, subject, recipients, status, message or "", datetime.now()))


def recent_downtime_reporting_logs(area_id=None, limit=100):
    sql = "SELECT r.*, a.name AS area_name FROM downtime_reporting_log r LEFT JOIN areas a ON a.id=r.area_id WHERE 1=1"
    params=[]
    if area_id:
        sql += " AND r.area_id=%s"; params.append(int(area_id))
    sql += " ORDER BY r.sent_at DESC, r.id DESC LIMIT %s"; params.append(int(limit))
    with get_cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def open_alarms(area_id=None):
    return list_events(area_id=area_id, stage=["open","in_progress"])


def dashboard_summary(area_id=None, date_from=None, date_to=None):
    q = """
        SELECT COUNT(*) AS total_events,
               SUM(stage IN ('open','in_progress')) AS active,
               SUM(stage IN ('stopped','leader_signed')) AS awaiting_signoff,
               SUM(stage='engineer_review') AS with_engineer,
               SUM(stage='approved') AS approved,
               SUM(stage='raw_closed') AS raw_only_closed,
               SUM(TIMESTAMPDIFF(SECOND,start_at,COALESCE(stop_at,NOW()))
                   * (start_at IS NOT NULL)) AS total_repair_seconds,
               SUM(TIMESTAMPDIFF(SECOND,reported_at,COALESCE(stop_at,NOW()))) AS total_downtime_seconds
        FROM downtime_events WHERE 1=1
    """
    params=[]
    if area_id:
        q+=" AND area_id=%s"; params.append(area_id)
    if date_from:
        q+=" AND reported_at >= %s"; params.append(date_from)
    if date_to:
        q+=" AND reported_at <= %s"; params.append(date_to)
    with get_cursor() as cur:
        cur.execute(q,params)
        row=cur.fetchone()
        # MySQL returns None for SUM() on an empty set.
        return {k:(0 if v is None else v) for k,v in row.items()}


def downtime_by_machine(area_id=None, date_from=None, date_to=None):
    q="""
        SELECT m.name AS machine_name, l.id AS line_id, l.name AS line_name,
               a.id AS area_id, a.name AS area_name, COUNT(*) AS events,
               SUM(TIMESTAMPDIFF(SECOND,e.reported_at,COALESCE(e.stop_at,NOW()))) AS downtime_seconds
        FROM downtime_events e
        JOIN machines m ON m.id=e.machine_id
        JOIN `lines` l ON l.id=e.line_id
        JOIN areas a ON a.id=e.area_id
        WHERE 1=1
    """
    params=[]
    if area_id:
        q+=" AND e.area_id=%s"; params.append(area_id)
    if date_from:
        q+=" AND e.reported_at >= %s"; params.append(date_from)
    if date_to:
        q+=" AND e.reported_at <= %s"; params.append(date_to)
    q+=" GROUP BY m.id, m.name, l.id, l.name, a.id, a.name ORDER BY l.name, downtime_seconds DESC"
    with get_cursor() as cur:
        cur.execute(q,params)
        return cur.fetchall()

