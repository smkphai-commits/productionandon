from pathlib import Path
p = Path('/mnt/data/v89_work')

db = p/'db.py'
s = db.read_text()
needle = '''        # Manual monthly baseline/import for data that predates this module.\n'''
insert = '''        # Independent MTBF / MTTR email reporting configuration.  This is\n        # intentionally separate from the Andon / Production alert scheduler:\n        # each Area has its own recipients, weekly/monthly switches, and send\n        # times, while the existing email transport credentials are reused.\n        cur.execute("""\n            CREATE TABLE IF NOT EXISTS mtbf_reporting_settings (\n                id INT AUTO_INCREMENT PRIMARY KEY,\n                area_id INT NOT NULL UNIQUE,\n                weekly_enabled TINYINT(1) NOT NULL DEFAULT 0,\n                weekly_time TIME NOT NULL DEFAULT '17:00:00',\n                monthly_enabled TINYINT(1) NOT NULL DEFAULT 0,\n                monthly_time TIME NOT NULL DEFAULT '17:00:00',\n                recipients TEXT NULL,\n                cc TEXT NULL,\n                updated_by INT NULL,\n                updated_at DATETIME NOT NULL,\n                last_weekly_sent_date DATE NULL,\n                last_monthly_sent_period CHAR(7) NULL,\n                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE CASCADE,\n                FOREIGN KEY (updated_by) REFERENCES users(id) ON DELETE SET NULL\n            ) ENGINE=InnoDB\n        """)\n\n        cur.execute("""\n            CREATE TABLE IF NOT EXISTS mtbf_reporting_log (\n                id BIGINT AUTO_INCREMENT PRIMARY KEY,\n                area_id INT NULL,\n                report_type VARCHAR(20) NOT NULL,\n                report_period VARCHAR(30) NOT NULL,\n                provider VARCHAR(32) NULL,\n                subject VARCHAR(255) NULL,\n                recipients TEXT NULL,\n                status VARCHAR(20) NOT NULL,\n                message TEXT NULL,\n                sent_at DATETIME NOT NULL,\n                INDEX idx_mtbf_reporting_log_area_time (area_id, sent_at),\n                FOREIGN KEY (area_id) REFERENCES areas(id) ON DELETE SET NULL\n            ) ENGINE=InnoDB\n        """)\n\n'''
if insert not in s:
    s=s.replace(needle, insert+needle)

# Append migration checks before end of _run_migrations, just before def _bootstrap_admin
marker='''\ndef _bootstrap_admin():\n'''
mig='''\n    # MTBF reporting tables are created above; normalize legacy settings/log\n    # timestamp columns when an older partially-created version exists.\n    for table, column, alter_clause in [\n        ("mtbf_reporting_settings", "updated_at", "MODIFY updated_at DATETIME NOT NULL"),\n        ("mtbf_reporting_log", "sent_at", "MODIFY sent_at DATETIME NOT NULL"),\n    ]:\n        cur.execute("""\n            SELECT COUNT(*) AS c FROM information_schema.COLUMNS\n            WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME=%s\n        """, (DB_NAME, table, column))\n        if cur.fetchone()["c"]:\n            cur.execute(f"ALTER TABLE `{table}` {alter_clause}")\n'''
if mig not in s:
    s=s.replace(marker, mig+marker)

# Add MTBF reporting DB functions before Andon machine section.
func_marker='''# ---------------------------------------------------------------------------\n# Andon machine / downtime functions\n# ---------------------------------------------------------------------------\n'''
funcs=r'''# ---------------------------------------------------------------------------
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
        sql += " WHERE r.weekly_enabled=1 OR r.monthly_enabled=1"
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


'''
if funcs not in s:
    s=s.replace(func_marker, funcs+func_marker)
db.write_text(s)
