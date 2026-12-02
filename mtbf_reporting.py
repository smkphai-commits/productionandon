"""Independent MTBF / MTTR weekly email reporting.

Weekly reporting uses the existing configured email transport credentials
(Gmail App Password or Outlook Graph) but has completely separate MTBF
report recipients and schedule stored per Area. Only the Weekly report is sent. The email body is the cumulative fiscal-year
summary with machine-level FY details; the ZIP attachment contains only the
FY machine summary and the cumulative summary for the report month.
"""

from datetime import date, datetime, timedelta
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile
from xml.sax.saxutils import escape

import pandas as pd

import db
import mail
from branding import SMK_BLUE, SMK_BLUE_DARK, _logo_b64

MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def _month_name(m):
    return MONTH_NAMES[int(m) - 1]


def _fy_start_year(d):
    return d.year if d.month >= 4 else d.year - 1


def fiscal_year_label(start_year):
    return f"FY{int(start_year) - 1921}"


def month_bounds(d):
    start = date(d.year, d.month, 1)
    if d.month == 12:
        nxt = date(d.year + 1, 1, 1)
    else:
        nxt = date(d.year, d.month + 1, 1)
    return start, nxt - timedelta(days=1)


def week_monday_friday(d):
    monday = d - timedelta(days=d.weekday())
    friday = monday + timedelta(days=4)
    return monday, friday


def last_working_day(year, month):
    if month == 12:
        d = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        d = date(year, month + 1, 1) - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def is_last_working_day(d):
    return d.weekday() < 5 and d == last_working_day(d.year, d.month)


def _parse_recipients(raw):
    if not raw:
        return []
    return [x.strip() for x in raw.replace(";", ",").split(",") if x.strip()]


def _safe_filename(value):
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(value)).strip("_") or "Area"


def _combine(daily_rows, history_rows, machine_rows):
    agg = {}
    for m in machine_rows:
        agg[m["id"]] = {
            "Machine": m["machine_name"],
            "Failures": 0,
            "Downtime (hr)": 0.0,
            "Operating time (hr)": 0.0,
        }
    for r in list(history_rows or []) + list(daily_rows or []):
        row = agg.get(r.get("machine_id"))
        if row is None:
            continue
        row["Failures"] += int(r.get("failures") or 0)
        row["Downtime (hr)"] += float(r.get("downtime_hours") or 0)
        row["Operating time (hr)"] += float(r.get("operating_hours") or 0)
    for row in agg.values():
        row["UP Time (hr)"] = max(0.0, row["Operating time (hr)"] - row["Downtime (hr)"])
        failures = row["Failures"]
        row["MTBF (hr)"] = row["UP Time (hr)"] / failures if failures else row["UP Time (hr)"]
        row["MTTR (hr)"] = row["Downtime (hr)"] / failures if failures else 0.0
    return list(agg.values())


def _kpis(rows):
    failures = sum(r["Failures"] for r in rows)
    downtime = sum(r["Downtime (hr)"] for r in rows)
    operating = sum(r["Operating time (hr)"] for r in rows)
    uptime = max(0.0, operating - downtime)
    mtbf = uptime / failures if failures else uptime
    mttr = downtime / failures if failures else 0.0
    return failures, downtime, operating, uptime, mtbf, mttr


def monthly_dataframe(area_id, target_date):
    machines = db.list_mtbf_monitoring_machines(area_id=area_id, enabled_only=True)
    ms, me = month_bounds(target_date)
    daily = db.list_mtbf_daily_records(area_id=area_id, date_from=ms, date_to=me)
    history = db.list_mtbf_monthly_history(area_id=area_id, year=target_date.year, month=target_date.month)
    rows = _combine(daily, history, machines)
    return pd.DataFrame(rows)[[
        "Machine", "Failures", "Downtime (hr)", "Operating time (hr)",
        "UP Time (hr)", "MTBF (hr)", "MTTR (hr)"
    ]]


def fy_dataframe(area_id, target_date):
    machines = db.list_mtbf_monitoring_machines(area_id=area_id, enabled_only=True)
    start_year = _fy_start_year(target_date)
    fy_start = date(start_year, 4, 1)
    fy_end = date(start_year + 1, 3, 31)
    # Do not include future dates when the report is sent before FY end.
    end_date = min(target_date, fy_end)
    daily = db.list_mtbf_daily_records(area_id=area_id, date_from=fy_start, date_to=end_date)
    history_all = db.list_mtbf_monthly_history(area_id=area_id)
    history = [
        h for h in history_all
        if (h["period_year"], h["period_month"]) >= (start_year, 4)
        and (h["period_year"], h["period_month"]) <= (end_date.year, end_date.month)
    ]
    rows = _combine(daily, history, machines)
    return pd.DataFrame(rows)[[
        "Machine", "Failures", "Downtime (hr)", "Operating time (hr)",
        "UP Time (hr)", "MTBF (hr)", "MTTR (hr)"
    ]]


def fy_trend_dataframe(area_id, target_date):
    """Return FY monthly trend with one row per machine per month."""
    machines = db.list_mtbf_monitoring_machines(area_id=area_id, enabled_only=True)
    start_year = _fy_start_year(target_date)
    end_date = target_date
    out = []
    for i in range(12):
        if i < 9:
            month = 4 + i
            year = start_year
        else:
            month = i - 8
            year = start_year + 1
        ms, me = month_bounds(date(year, month, 1))
        if ms > end_date:
            break
        me = min(me, end_date)
        daily = db.list_mtbf_daily_records(area_id=area_id, date_from=ms, date_to=me)
        history = db.list_mtbf_monthly_history(area_id=area_id, year=year, month=month)
        rows = _combine(daily, history, machines)
        for row in rows:
            out.append({
                "Month": f"{_month_name(month)} {year}",
                "Machine": row["Machine"],
                "Failures": row["Failures"],
                "Downtime (hr)": row["Downtime (hr)"],
                "Operating time (hr)": row["Operating time (hr)"],
                "UP Time (hr)": row["UP Time (hr)"],
                "MTBF (hr)": row["MTBF (hr)"],
                "MTTR (hr)": row["MTTR (hr)"],
            })
    return pd.DataFrame(out, columns=[
        "Month", "Machine", "Failures", "Downtime (hr)",
        "Operating time (hr)", "UP Time (hr)", "MTBF (hr)", "MTTR (hr)"
    ])


def weekly_dataframe(area_id, target_date):
    monday, friday = week_monday_friday(target_date)
    end_date = min(friday, date.today()) if friday >= date.today() else friday
    if end_date < monday:
        end_date = monday
    machines = db.list_mtbf_monitoring_machines(area_id=area_id, enabled_only=True)
    daily = db.list_mtbf_daily_records(area_id=area_id, date_from=monday, date_to=end_date)
    # Weekly report is intentionally raw/daily only. Historical monthly totals
    # cannot be allocated to a particular week without inventing daily values.
    rows = _combine(daily, [], machines)
    return pd.DataFrame(rows)[[
        "Machine", "Failures", "Downtime (hr)", "Operating time (hr)",
        "UP Time (hr)", "MTBF (hr)", "MTTR (hr)"
    ]], monday, end_date


def _table_html(df):
    if df.empty:
        return "<p style='color:#6d7c8c;'>No MTBF / MTTR data recorded for this period.</p>"
    body=[]
    for _, r in df.iterrows():
        cells=[]
        for col in df.columns:
            v=r[col]
            if isinstance(v, float):
                txt=f"{v:,.2f}"
            else:
                txt=str(v)
            cells.append(f"<td style='padding:7px;border-bottom:1px solid #e7edf3;font-size:12px;'>{txt}</td>")
        body.append("<tr>"+"".join(cells)+"</tr>")
    heads="".join(f"<th style='padding:8px;background:{SMK_BLUE};color:white;text-align:left;font-size:12px;'>{c}</th>" for c in df.columns)
    return f"<div style='overflow-x:auto;'><table style='border-collapse:collapse;width:100%;'><tr>{heads}</tr>{''.join(body)}</table></div>"


def _wrap(inner, preheader):
    logo = _logo_b64() if callable(_logo_b64) else ""
    logo_html = f"<img src='data:image/png;base64,{logo}' style='max-height:44px;max-width:190px;'>" if logo else ""
    return f"""<!doctype html><html><head><meta charset='utf-8'></head>
    <body style='margin:0;padding:0;background:#eef1f4;'><div style='display:none'>{preheader}</div>
    <table width='100%' cellpadding='0' cellspacing='0' style='background:#eef1f4;padding:24px 0;'><tr><td align='center'>
    <div style='width:100%;max-width:640px;background:#fff;border:1px solid #d9e2ea;'>
      <div style='padding:16px 20px;border-bottom:1px solid #e6edf2;'>{logo_html}</div>
      <div style='background:{SMK_BLUE};padding:18px 20px;color:white;font-size:21px;font-weight:700;'>MTBF & MTTR Monitoring Report</div>
      <div style='padding:20px;'>{inner}</div>
      <div style='padding:14px 20px;color:#7a8894;font-size:11px;border-top:1px solid #e6edf2;'>Automated MTBF / MTTR report — independent of Production / Andon alerts.</div>
    </div></td></tr></table></body></html>"""


def _xlsx_col_letter(n):
    out = ""
    n = int(n)
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _xlsx_safe_value(v):
    if v is None:
        return ""
    if hasattr(v, "item"):
        try:
            v = v.item()
        except Exception:
            pass
    return v


def dataframe_to_xlsx_bytes(df, sheet_name="MTBF_MTTR"):
    """Create a dependency-free XLSX workbook with fixed numeric formats.

    Text columns are written as explicit strings and numeric columns use fixed
    decimal/integer formats, preventing Excel from auto-converting values to
    scientific notation when the workbook is opened.
    """
    sheet_name = str(sheet_name)[:31] or "MTBF_MTTR"
    columns = list(df.columns)
    rows = [columns] + [list(row) for row in df.itertuples(index=False, name=None)]

    def cell_xml(row_idx, col_idx, value, header=False):
        ref = f"{_xlsx_col_letter(col_idx)}{row_idx}"
        value = _xlsx_safe_value(value)
        if header or isinstance(value, str) or value == "":
            txt = escape(str(value))
            style = ' s="1"' if header else ''
            return f'<c r="{ref}" t="inlineStr"{style}><is><t>{txt}</t></is></c>'
        if isinstance(value, bool):
            return f'<c r="{ref}" t="b"><v>{1 if value else 0}</v></c>'
        try:
            num = float(value)
        except Exception:
            txt = escape(str(value))
            return f'<c r="{ref}" t="inlineStr"><is><t>{txt}</t></is></c>'
        col_name = str(columns[col_idx - 1]).lower()
        style = 2 if "failures" in col_name else 3
        if style == 2:
            text_num = str(int(round(num)))
        else:
            text_num = f"{num:.6f}".rstrip("0").rstrip(".") or "0"
        return f'<c r="{ref}" s="{style}"><v>{text_num}</v></c>'

    sheet_rows = []
    for r_idx, row in enumerate(rows, start=1):
        cells = [cell_xml(r_idx, c_idx, value, header=(r_idx == 1)) for c_idx, value in enumerate(row, start=1)]
        sheet_rows.append('<row r="%d">%s</row>' % (r_idx, ''.join(cells)))

    widths = []
    for col in columns:
        vals = [] if df.empty else [str(_xlsx_safe_value(v)) for v in df[col].tolist()]
        max_len = max([len(str(col))] + [len(v) for v in vals])
        widths.append(min(34, max(12, max_len + 2)))
    cols_xml = ''.join(
        '<col min="%d" max="%d" width="%.1f" customWidth="1"/>' % (i + 1, i + 1, w)
        for i, w in enumerate(widths)
    )
    ws = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<cols>' + cols_xml + '</cols>'
        '<sheetData>' + ''.join(sheet_rows) + '</sheetData>'
        '</worksheet>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>'
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="' + escape(sheet_name) + '" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>'
    )
    styles = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<numFmts count="2"><numFmt numFmtId="164" formatCode="0"/><numFmt numFmtId="165" formatCode="0.00"/></numFmts>'
        '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF387DCE"/><bgColor indexed="64"/></patternFill></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="4">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="1" borderId="0" xfId="0"/>'
        '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '</cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        '</styleSheet>'
    )
    bio = BytesIO()
    with ZipFile(bio, "w", ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/styles.xml", styles)
        zf.writestr("xl/worksheets/sheet1.xml", ws)
    return bio.getvalue()


def build_report_html(area_id, report_type="weekly", target_date=None):
    target_date = target_date or date.today()
    if str(report_type).lower() != "weekly":
        raise ValueError("Only weekly MTBF / MTTR reporting is enabled.")

    area = db.get_area(area_id) or {"name": f"Area {area_id}"}
    area_name = area["name"]
    monday, friday = week_monday_friday(target_date)
    end_date = min(friday, date.today()) if friday >= date.today() else friday
    if end_date < monday:
        end_date = monday

    # The weekly email is a FY-cumulative report.  The weekly period is
    # retained in the heading for traceability, but the main content is the
    # cumulative FY area total plus cumulative FY machine-level details.
    fy_df = fy_dataframe(area_id, end_date)
    fy_records = fy_df.to_dict("records") if not fy_df.empty else []
    f, dt, op, up, mbf, mtr = _kpis(fy_records)
    start_year = _fy_start_year(end_date)
    fy_label = fiscal_year_label(start_year)

    area_summary_df = pd.DataFrame([{
        "Fiscal Year": fy_label,
        "Failures": f,
        "Downtime (hr)": dt,
        "Operating time (hr)": op,
        "UP Time (hr)": up,
        "MTBF (hr)": mbf,
        "MTTR (hr)": mtr,
    }])

    machine_columns = [
        "Machine", "Failures", "Downtime (hr)", "Operating time (hr)",
        "UP Time (hr)", "MTBF (hr)", "MTTR (hr)",
    ]
    machine_summary_df = fy_df[machine_columns].copy() if not fy_df.empty else pd.DataFrame(columns=machine_columns)

    inner = f"""
      <h2 style='margin:0 0 4px;color:{SMK_BLUE_DARK};'>{area_name}</h2>
      <div style='color:#6d7c8c;margin-bottom:16px;'>Weekly MTBF & MTTR Report</div>
      <div style='font-size:13px;color:#566879;margin-bottom:16px;'>
        Week ending: <b>{end_date:%d %b %Y}</b> &nbsp;|&nbsp;
        FY cumulative through: <b>{end_date:%d %b %Y}</b> &nbsp;|&nbsp;
        Fiscal Year: <b>{fy_label}</b>
      </div>

      <table width='100%' cellpadding='0' cellspacing='0' style='margin-bottom:18px;'>
        <tr>
          <td style='padding:8px 4px;'><b>FY Failures</b><br>{f:,}</td>
          <td style='padding:8px 4px;'><b>FY Downtime</b><br>{dt:,.2f} h</td>
          <td style='padding:8px 4px;'><b>FY Operating</b><br>{op:,.2f} h</td>
          <td style='padding:8px 4px;'><b>FY MTBF</b><br>{mbf:,.2f} h</td>
          <td style='padding:8px 4px;'><b>FY MTTR</b><br>{mtr:,.2f} h</td>
        </tr>
      </table>

      <h3 style='color:{SMK_BLUE_DARK};margin:16px 0 8px;'>Cumulative Fiscal Year Summary — {fy_label}</h3>
      {_table_html(area_summary_df)}

      <h3 style='color:{SMK_BLUE_DARK};margin:22px 0 8px;'>Machine-Level FY Details — Cumulative {fy_label}</h3>
      {_table_html(machine_summary_df)}

      <p style='font-size:12px;color:#718191;margin-top:16px;'>
        Fiscal year runs April through March. The attached ZIP contains only
        the cumulative FY machine summary and the cumulative MTBF / MTTR
        summary for {end_date:%B %Y}.
      </p>
    """
    return _wrap(inner, f"Weekly cumulative FY MTBF / MTTR report for {area_name}")

def build_attachments_zip(area_id, target_date=None):
    target_date = target_date or date.today()
    area = db.get_area(area_id) or {"name": f"Area {area_id}"}
    area_name = _safe_filename(area["name"])

    # Only these two files are attached to the weekly report:
    #   1) cumulative FY machine summary
    #   2) cumulative MTBF / MTTR summary for the specific report month
    monthly_df = monthly_dataframe(area_id, target_date)
    fy_df = fy_dataframe(area_id, target_date)
    fy_label = fiscal_year_label(_fy_start_year(target_date))

    # Use real XLSX workbooks, not CSV, so Excel opens the reports directly
    # without the CSV import/scientific-notation warning. Numeric cells use
    # fixed formats and values are emitted with bounded decimal precision.
    monthly_xlsx = dataframe_to_xlsx_bytes(
        monthly_df, sheet_name=f"{target_date:%Y-%m} Monthly"
    )
    fy_xlsx = dataframe_to_xlsx_bytes(
        fy_df, sheet_name=f"{fy_label} FY Summary"
    )

    bio = BytesIO()
    with ZipFile(bio, "w", ZIP_DEFLATED) as zf:
        zf.writestr(
            f"MTBF_MTTR_{fy_label}_{area_name}_Machine_Summary.xlsx",
            fy_xlsx,
        )
        zf.writestr(
            f"MTBF_MTTR_{area_name}_{target_date:%Y-%m}_Monthly_Cumulative.xlsx",
            monthly_xlsx,
        )
    return bio.getvalue(), f"MTBF_MTTR_Weekly_Report_{area_name}_{target_date:%Y-%m}.zip"

def send_report(area_id, report_type="weekly", target_date=None, report_now=False):
    target_date = target_date or date.today()
    if str(report_type).lower() != "weekly":
        return False, "Only weekly MTBF / MTTR reporting is enabled."
    settings = db.get_email_settings() or {}
    reporting = db.get_mtbf_reporting_settings(area_id) or {}
    to_list = _parse_recipients(reporting.get("recipients") or "")
    cc_list = _parse_recipients(reporting.get("cc") or "")
    if not to_list:
        return False, "No MTBF / MTTR reporting recipients are configured for this Area."
    html = build_report_html(area_id, "weekly", target_date)
    attachment_bytes, attachment_filename = build_attachments_zip(area_id, target_date)
    area = db.get_area(area_id) or {"name": f"Area {area_id}"}
    monday, friday = week_monday_friday(target_date)
    period = f"{monday:%Y-%m-%d}_to_{friday:%Y-%m-%d}"
    fy_label = fiscal_year_label(_fy_start_year(target_date))
    subject = f"SMK MTBF & MTTR Weekly Report - {area['name']} - {fy_label} - {friday:%Y-%m-%d}"
    provider = (settings.get("email_provider") or "gmail")
    try:
        mail.send_configured_email(
            subject, html, to_list, cc_list, settings,
            attachment_bytes, attachment_filename,
        )
        db.log_mtbf_reporting(area_id, "weekly", period, provider, subject,
                              ", ".join(to_list), "sent",
                              "Email accepted by configured provider.")
        return True, f"MTBF / MTTR weekly report accepted for: {', '.join(to_list)}"
    except Exception as exc:
        msg = f"Email send failed: {type(exc).__name__}: {exc}"
        db.log_mtbf_reporting(area_id, "weekly", period, provider, subject,
                              ", ".join(to_list), "failed", msg)
        return False, msg
