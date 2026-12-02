"""Official downtime reporting, sourced from the approved Official Register.

Engineer-approved manual and Andon rows and explicitly labeled legacy-imported
rows are included. Legacy imports are not represented as Engineer-approved.
Raw Andon history remains separately available. Reports are Area-scoped and use
the shared configured Gmail/Outlook transport.
"""

from datetime import date, datetime, timedelta
from html import escape
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile
from xml.etree import ElementTree as ET

import pandas as pd

import db
import mail
from branding import SMK_BLUE, SMK_BLUE_DARK, _logo_b64


def fiscal_year_label(start_year):
    return f"FY{int(start_year) - 1921}"


def fiscal_start_year(target_date):
    return target_date.year if target_date.month >= 4 else target_date.year - 1


def last_working_day(year, month):
    if month == 12:
        last = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    while last.weekday() >= 5:
        last -= timedelta(days=1)
    return last


def is_last_working_day(d):
    return d.weekday() < 5 and d == last_working_day(d.year, d.month)


def period_bounds(report_type, target_date):
    """Return the reporting range.

    Weekly and Monthly now use one cumulative month-to-date reporting basis:
    the first calendar day of the month through the supplied report date.
    The report is sent on the Area's selected Monday-Friday weekday, so each
    scheduled mail accumulates the full month's downtime to date. FY remains April-to-March.
    """
    kind = str(report_type).lower()
    if kind in ("weekly", "monthly", "monthly_cumulative", "cumulative monthly"):
        start = date(target_date.year, target_date.month, 1)
        end = target_date
        return start, end, f"{target_date:%B %Y} · Month-to-date through {end:%d %b %Y}"
    if kind in ("fy", "fiscal", "fiscal year"):
        fy_start = fiscal_start_year(target_date)
        start = date(fy_start, 4, 1)
        end = date(fy_start + 1, 3, 31)
        return start, min(end, target_date), fiscal_year_label(fy_start)
    raise ValueError("Report type must be weekly, monthly cumulative, or FY.")


def records_dataframe(area_id, start_date, end_date):
    rows = db.list_official_downtime_records(
        area_id=area_id,
        approval_status=["approved", "legacy_imported"],
        source_type=["manual", "andon", "legacy"],
        date_from=datetime.combine(start_date, datetime.min.time()),
        date_to=datetime.combine(end_date, datetime.max.time()),
        limit=50000,
    )
    prepared = []
    for r in rows:
        reported = r.get("reported_at")
        repaired = r.get("repair_end_at")
        repair_start = r.get("repair_start_at")
        downtime_hours = 0.0
        repair_hours = 0.0
        try:
            if reported and repaired:
                downtime_hours = max(0.0, (repaired - reported).total_seconds() / 3600.0)
        except Exception:
            pass
        try:
            if repair_start and repaired:
                repair_hours = max(0.0, (repaired - repair_start).total_seconds() / 3600.0)
        except Exception:
            pass
        prepared.append({
            "ID": r.get("id"),
            "Area": r.get("area_name"),
            "Line": r.get("line_name"),
            "Machine": r.get("machine_name"),
            "Source": ("Legacy Import" if r.get("source_type") == "legacy" else "Andon (Engineer-approved)" if r.get("source_type") == "andon" else "Manual"),
            "Workbook Area": r.get("legacy_area_name") or "",
            "Workbook Month": r.get("legacy_month") or "",
            "Workbook Section": r.get("legacy_section") or "",
            "Workbook Machine": r.get("legacy_machine_name") or "",
            "Workbook Remarks": r.get("legacy_remarks") or "",
            "Source File": r.get("source_file_name") or "",
            "Source Sheet / Row": (f"{r.get('legacy_source_sheet')}!{r.get('legacy_source_row')}" if r.get("legacy_source_sheet") else ""),
            "Reported At": reported,
            "Time Responded": r.get("time_responded"),
            "Downtime Details": r.get("downtime_details") or "",
            "Action Taken": r.get("action_taken") or "",
            "Start of Repair Time": repair_start or r.get("time_responded"),
            "End of Repair Time": repaired,
            "Technician": r.get("technician_name") or "",
            "Downtime (hr)": downtime_hours,
            "Repair Time (hr)": repair_hours,
        })
    return pd.DataFrame(prepared, columns=[
        "ID", "Area", "Line", "Machine", "Source", "Workbook Area", "Workbook Month",
        "Workbook Section", "Workbook Machine", "Workbook Remarks", "Source File", "Source Sheet / Row",
        "Reported At", "Time Responded", "Downtime Details", "Action Taken",
        "Start of Repair Time", "End of Repair Time", "Technician",
        "Downtime (hr)", "Repair Time (hr)",
    ])


def machine_summary(df):
    """Summarize official downtime by machine, using repair time as the primary basis.

    Downtime-to-response remains available in the detailed register, but machine
    contribution/ranking summaries are based on the actual repair interval only.
    """
    columns = [
        "Line", "Machine", "Occurrences", "Repair Time (hr)",
        "Average Repair (hr)", "Repair Time Rank", "Occurrence Rank",
        "Repair Time Share (%)", "Occurrence Share (%)",
    ]
    if df is None or df.empty:
        return pd.DataFrame(columns=columns)
    grouped = (df.groupby(["Line", "Machine"], dropna=False)
               .agg(Occurrences=("ID", "count"),
                    **{"Repair Time (hr)": ("Repair Time (hr)", "sum")})
               .reset_index())
    total_repair = float(grouped["Repair Time (hr)"].sum() or 0)
    total_occurrences = int(grouped["Occurrences"].sum() or 0)
    grouped["Average Repair (hr)"] = grouped.apply(
        lambda r: float(r["Repair Time (hr)"]) / int(r["Occurrences"]) if r["Occurrences"] else 0.0,
        axis=1,
    )
    grouped["Repair Time Rank"] = grouped["Repair Time (hr)"].rank(method="min", ascending=False).astype(int)
    grouped["Occurrence Rank"] = grouped["Occurrences"].rank(method="min", ascending=False).astype(int)
    grouped["Repair Time Share (%)"] = grouped["Repair Time (hr)"].apply(
        lambda v: (float(v) / total_repair * 100.0) if total_repair else 0.0
    )
    grouped["Occurrence Share (%)"] = grouped["Occurrences"].apply(
        lambda v: (int(v) / total_occurrences * 100.0) if total_occurrences else 0.0
    )
    grouped = grouped.sort_values(["Repair Time (hr)", "Occurrences"], ascending=[False, False])
    return grouped[columns]


def monthly_summary_from_records(records, fiscal_start_year_value):
    """Aggregate records into 12 April-to-March buckets without another DB query."""
    fy_start = int(fiscal_start_year_value)
    fy_end = fy_start + 1
    month_specs = [(fy_start, m) for m in range(4, 13)] + [(fy_end, m) for m in range(1, 4)]
    totals = {(year, month): {
        "Month": date(year, month, 1).strftime("%b %Y"),
        "Month Start": date(year, month, 1),
        "Occurrences": 0,
        "Downtime (hr)": 0.0,
        "Repair Time (hr)": 0.0,
    } for year, month in month_specs}

    if records is not None and not records.empty:
        for _, row in records.iterrows():
            reported = row.get("Reported At")
            if reported is None or pd.isna(reported):
                continue
            key = (reported.year, reported.month)
            bucket = totals.get(key)
            if bucket is None:
                continue
            bucket["Occurrences"] += 1
            bucket["Downtime (hr)"] += float(row.get("Downtime (hr)") or 0)
            bucket["Repair Time (hr)"] += float(row.get("Repair Time (hr)") or 0)

    summary = pd.DataFrame([totals[key] for key in month_specs])
    summary["Occurrences"] = summary["Occurrences"].astype(int)
    summary["Downtime (hr)"] = summary["Downtime (hr)"].round(2)
    summary["Repair Time (hr)"] = summary["Repair Time (hr)"].round(2)
    return summary


def fiscal_monthly_summary(area_id, fiscal_start_year_value, as_of=None):
    """Return 12 April-to-March monthly totals for one Area and fiscal year."""
    fy_start = int(fiscal_start_year_value)
    start_date = date(fy_start, 4, 1)
    end_date = date(fy_start + 1, 3, 31)
    if as_of is not None:
        end_date = min(end_date, as_of)
    records = records_dataframe(area_id, start_date, end_date)
    return monthly_summary_from_records(records, fy_start), records


def report_data(area_id, report_type="weekly", target_date=None):
    target_date = target_date or date.today()
    start, end, label = period_bounds(report_type, target_date)
    period_df = records_dataframe(area_id, start, end)
    period_summary = machine_summary(period_df)

    fy_start = fiscal_start_year(target_date)
    fy_from = date(fy_start, 4, 1)
    fy_to = min(date(fy_start + 1, 3, 31), target_date)
    fy_df = records_dataframe(area_id, fy_from, fy_to)
    fy_summary = machine_summary(fy_df)
    fy_monthly = monthly_summary_from_records(fy_df, fy_start)
    return {
        "label": label,
        "start": start,
        "end": end,
        "period_records": period_df,
        "period_summary": period_summary,
        "fy_label": fiscal_year_label(fy_start),
        "fy_start": fy_from,
        "fy_end": fy_to,
        "fy_records": fy_df,
        "fy_summary": fy_summary,
        "fy_monthly_summary": fy_monthly,
    }


def _fmt(v, digits=2):
    try:
        return f"{float(v):,.{digits}f}"
    except Exception:
        return str(v or "—")


def _table_html(df, max_rows=None):
    if df is None or df.empty:
        return "<p style='color:#6b7280;'>No official downtime records for this period.</p>"
    show = df.head(max_rows) if max_rows else df
    th = "".join(
        f"<th style='background:{SMK_BLUE};color:white;padding:8px;text-align:left;font-size:12px;'>{escape(str(c))}</th>"
        for c in show.columns
    )
    body = []
    for _, row in show.iterrows():
        cells = []
        for col, value in row.items():
            if isinstance(value, float):
                text = _fmt(value)
            else:
                text = "—" if pd.isna(value) else str(value)
            cells.append(f"<td style='border-bottom:1px solid #e5e7eb;padding:7px;font-size:12px;'>{escape(text)}</td>")
        body.append("<tr>" + "".join(cells) + "</tr>")
    return "<table cellpadding='0' cellspacing='0' style='border-collapse:collapse;width:100%;'><tr>" + th + "</tr>" + "".join(body) + "</table>"


def _monthly_trend_html(summary_df, target_date):
    """Build an email-safe vertical bar chart with months ordered left-to-right.

    A table-based chart is used for compatibility with Outlook and Lotus Notes.
    Fiscal months follow April through March across the horizontal axis; the
    bar heights represent total repair hours.
    """
    if summary_df is None or summary_df.empty:
        return "<p style='color:#6b7280;'>No monthly downtime history is available.</p>"

    chart_rows = []
    for _, row in summary_df.iterrows():
        try:
            value = max(0.0, float(row.get("Repair Time (hr)") or 0))
        except (TypeError, ValueError):
            value = 0.0
        try:
            occurrences = int(row.get("Occurrences") or 0)
        except (TypeError, ValueError):
            occurrences = 0
        month_start = row.get("Month Start")
        is_current = bool(
            month_start is not None
            and target_date.year == month_start.year
            and target_date.month == month_start.month
        )
        label = str(row.get("Month") or "")
        # Use compact month labels (Apr, May, ...) while retaining the FY order.
        short_label = label[:3]
        chart_rows.append({
            "value": value,
            "occurrences": occurrences,
            "is_current": is_current,
            "label": short_label,
        })

    max_value = max((item["value"] for item in chart_rows), default=0.0)
    chart_height = 112
    value_cells = []
    bar_cells = []
    month_cells = []
    for item in chart_rows:
        value = item["value"]
        bar_height = int(round((value / max_value) * 96)) if max_value else 0
        bar_height = min(96, max(0, bar_height))
        bar_color = SMK_BLUE_DARK if item["is_current"] else SMK_BLUE
        bg = "#eef4fb" if item["is_current"] else "#ffffff"
        value_cells.append(
            f"<td align='center' valign='bottom' style='padding:4px 1px 3px;"
            f"background:{bg};font-size:10px;white-space:nowrap;'>"
            f"<b>{value:,.2f}</b><br><span style='color:#65758b;font-size:9px;'>"
            f"{item['occurrences']:,} occ.</span></td>"
        )
        if bar_height > 0:
            bar_html = (
                f"<table role='presentation' align='center' width='58%' cellpadding='0' cellspacing='0' "
                f"style='border-collapse:collapse;'><tr><td height='{bar_height}' bgcolor='{bar_color}' "
                f"style='height:{bar_height}px;background:{bar_color};font-size:1px;line-height:1px;'>&nbsp;</td></tr></table>"
            )
        else:
            bar_html = "&nbsp;"
        bar_cells.append(
            f"<td align='center' valign='bottom' height='{chart_height}' "
            f"style='height:{chart_height}px;padding:0 2px 0;background:{bg};"
            f"border-bottom:1px solid #9aaabd;'>{bar_html}</td>"
        )
        month_cells.append(
            f"<td align='center' style='padding:5px 1px 2px;background:{bg};"
            f"font-size:10px;font-weight:bold;color:#52657a;'>{escape(item['label'])}</td>"
        )

    return (
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' "
        "style='width:100%;table-layout:fixed;border-collapse:collapse;'>"
        "<tr>" + "".join(value_cells) + "</tr>"
        "<tr>" + "".join(bar_cells) + "</tr>"
        "<tr>" + "".join(month_cells) + "</tr>"
        "</table>"
        "<p style='margin:5px 0 0;font-size:10px;color:#65758b;'>"
        "Repair time (hours) · months read from left to right, April through March.</p>"
    )


def _xlsx_col_letter(index):
    result = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def build_monthly_detail_xlsx(records_df):
    """Create a minimal, standards-compliant XLSX with current-month details.

    This uses only Python's standard library, so the reporting email does not
    depend on openpyxl or xlsxwriter being installed on the production server.
    The workbook contains exactly the eight requested columns.
    """
    headers = [
        "M/Y", "DATE", "AREA", "MACHINE", "DOWNTIME DETAILS",
        "ACTION TAKEN", "TOTAL REPAIR TIME", "PIC",
    ]
    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ns_pkg_rel = "http://schemas.openxmlformats.org/package/2006/relationships"
    ns_ct = "http://schemas.openxmlformats.org/package/2006/content-types"
    ET.register_namespace("", ns_main)
    ET.register_namespace("r", ns_rel)

    def qn(namespace, name):
        return f"{{{namespace}}}{name}"

    def inline_cell(ref, value, style=None):
        attrs = {"r": ref, "t": "inlineStr"}
        if style is not None:
            attrs["s"] = str(style)
        cell = ET.Element(qn(ns_main, "c"), attrs)
        inline = ET.SubElement(cell, qn(ns_main, "is"))
        text_node = ET.SubElement(inline, qn(ns_main, "t"))
        text_node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        text_node.text = "" if value is None else str(value)
        return cell

    def number_cell(ref, value, style=2):
        cell = ET.Element(qn(ns_main, "c"), {"r": ref, "s": str(style)})
        val = ET.SubElement(cell, qn(ns_main, "v"))
        # Repair duration is reported in whole minutes; avoid displaying or
        # persisting a trailing decimal fraction in the Excel detail sheet.
        val.text = str(int(round(float(value))))
        return cell

    def date_cell(ref, value):
        cell = ET.Element(qn(ns_main, "c"), {"r": ref, "s": "3"})
        val = ET.SubElement(cell, qn(ns_main, "v"))
        base_date = date(1899, 12, 30)
        val.text = str((value - base_date).days)
        return cell

    sheet = ET.Element(qn(ns_main, "worksheet"))
    views = ET.SubElement(sheet, qn(ns_main, "sheetViews"))
    view = ET.SubElement(views, qn(ns_main, "sheetView"), {"workbookViewId": "0"})
    ET.SubElement(view, qn(ns_main, "pane"), {
        "ySplit": "1", "topLeftCell": "A2", "activePane": "bottomLeft", "state": "frozen"
    })
    ET.SubElement(sheet, qn(ns_main, "sheetFormatPr"), {"defaultRowHeight": "19"})
    cols = ET.SubElement(sheet, qn(ns_main, "cols"))
    widths = [12, 14, 14, 30, 42, 42, 20, 24]
    for idx, width in enumerate(widths, 1):
        ET.SubElement(cols, qn(ns_main, "col"), {
            "min": str(idx), "max": str(idx), "width": str(width), "customWidth": "1"
        })
    sheet_data = ET.SubElement(sheet, qn(ns_main, "sheetData"))
    header_row = ET.SubElement(sheet_data, qn(ns_main, "row"), {"r": "1", "ht": "28", "customHeight": "1"})
    for i, header in enumerate(headers, 1):
        header_row.append(inline_cell(f"{_xlsx_col_letter(i)}1", header, style=1))

    source_records = []
    if records_df is not None and not records_df.empty:
        ordered_df = records_df.sort_values("Reported At", ascending=True, na_position="last") if "Reported At" in records_df.columns else records_df
        source_records = ordered_df.to_dict(orient="records")
    for row_idx, record in enumerate(source_records, start=2):
        row = ET.SubElement(sheet_data, qn(ns_main, "row"), {"r": str(row_idx), "ht": "30", "customHeight": "1"})
        reported = record.get("Reported At")
        try:
            if reported is not None and not pd.isna(reported):
                reported_date = reported.date() if hasattr(reported, "date") else reported
                my_value = reported_date.strftime("%Y/%m")
                date_value = reported_date.strftime("%d/%m/%Y")
            else:
                my_value = ""
                date_value = ""
        except Exception:
            my_value = ""
            date_value = ""
        repair_hours = record.get("Repair Time (hr)") or 0
        try:
            repair_minutes = float(repair_hours) * 60.0
        except (TypeError, ValueError):
            repair_minutes = 0.0
        values = [
            my_value,
            date_value,
            record.get("Area") or "",
            record.get("Machine") or "",
            record.get("Downtime Details") or "",
            record.get("Action Taken") or "",
            repair_minutes,
            record.get("Technician") or "",
        ]
        for col_idx, value in enumerate(values, 1):
            ref = f"{_xlsx_col_letter(col_idx)}{row_idx}"
            if col_idx == 2 and reported is not None and not pd.isna(reported):
                report_date = reported.date() if hasattr(reported, "date") else reported
                row.append(date_cell(ref, report_date))
            elif col_idx == 7:
                row.append(number_cell(ref, value))
            else:
                row.append(inline_cell(ref, value))

    last_row = max(1, len(source_records) + 1)
    ET.SubElement(sheet, qn(ns_main, "autoFilter"), {"ref": f"A1:H{last_row}"})
    ET.SubElement(sheet, qn(ns_main, "pageMargins"), {
        "left": "0.25", "right": "0.25", "top": "0.5", "bottom": "0.5", "header": "0.2", "footer": "0.2"
    })

    styles = ET.Element(qn(ns_main, "styleSheet"))
    num_fmts = ET.SubElement(styles, qn(ns_main, "numFmts"), {"count": "2"})
    ET.SubElement(num_fmts, qn(ns_main, "numFmt"), {"numFmtId": "164", "formatCode": "dd/mm/yyyy"})
    ET.SubElement(num_fmts, qn(ns_main, "numFmt"), {"numFmtId": "165", "formatCode": "0"})
    fonts = ET.SubElement(styles, qn(ns_main, "fonts"), {"count": "2"})
    ET.SubElement(fonts, qn(ns_main, "font"))
    header_font = ET.SubElement(fonts, qn(ns_main, "font"))
    ET.SubElement(header_font, qn(ns_main, "b"))
    ET.SubElement(header_font, qn(ns_main, "color"), {"rgb": "FFFFFFFF"})
    ET.SubElement(header_font, qn(ns_main, "sz"), {"val": "10"})
    fills = ET.SubElement(styles, qn(ns_main, "fills"), {"count": "3"})
    ET.SubElement(fills, qn(ns_main, "fill")).append(ET.Element(qn(ns_main, "patternFill"), {"patternType": "none"}))
    ET.SubElement(fills, qn(ns_main, "fill")).append(ET.Element(qn(ns_main, "patternFill"), {"patternType": "gray125"}))
    header_fill = ET.SubElement(fills, qn(ns_main, "fill"))
    ET.SubElement(header_fill, qn(ns_main, "patternFill"), {"patternType": "solid"}).append(
        ET.Element(qn(ns_main, "fgColor"), {"rgb": "FF387DCE"})
    )
    borders = ET.SubElement(styles, qn(ns_main, "borders"), {"count": "1"})
    ET.SubElement(borders, qn(ns_main, "border"))
    cell_style_xfs = ET.SubElement(styles, qn(ns_main, "cellStyleXfs"), {"count": "1"})
    ET.SubElement(cell_style_xfs, qn(ns_main, "xf"), {"numFmtId": "0", "fontId": "0", "fillId": "0", "borderId": "0"})
    cell_xfs = ET.SubElement(styles, qn(ns_main, "cellXfs"), {"count": "4"})
    ET.SubElement(cell_xfs, qn(ns_main, "xf"), {"numFmtId": "0", "fontId": "0", "fillId": "0", "borderId": "0", "xfId": "0"})
    header_xf = ET.SubElement(cell_xfs, qn(ns_main, "xf"), {"numFmtId": "0", "fontId": "1", "fillId": "2", "borderId": "0", "xfId": "0", "applyFont": "1", "applyFill": "1", "applyAlignment": "1"})
    ET.SubElement(header_xf, qn(ns_main, "alignment"), {"horizontal": "center", "vertical": "center", "wrapText": "1"})
    ET.SubElement(cell_xfs, qn(ns_main, "xf"), {"numFmtId": "165", "fontId": "0", "fillId": "0", "borderId": "0", "xfId": "0", "applyNumberFormat": "1"})
    ET.SubElement(cell_xfs, qn(ns_main, "xf"), {"numFmtId": "164", "fontId": "0", "fillId": "0", "borderId": "0", "xfId": "0", "applyNumberFormat": "1"})
    cell_styles = ET.SubElement(styles, qn(ns_main, "cellStyles"), {"count": "1"})
    ET.SubElement(cell_styles, qn(ns_main, "cellStyle"), {"name": "Normal", "xfId": "0", "builtinId": "0"})

    workbook = ET.Element(qn(ns_main, "workbook"))
    sheets = ET.SubElement(workbook, qn(ns_main, "sheets"))
    ET.SubElement(sheets, qn(ns_main, "sheet"), {"name": "Downtime Details", "sheetId": "1", f"{{{ns_rel}}}id": "rId1"})

    root_rels = ET.Element(qn(ns_pkg_rel, "Relationships"))
    ET.SubElement(root_rels, qn(ns_pkg_rel, "Relationship"), {
        "Id": "rId1", "Type": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument", "Target": "xl/workbook.xml"
    })
    workbook_rels = ET.Element(qn(ns_pkg_rel, "Relationships"))
    ET.SubElement(workbook_rels, qn(ns_pkg_rel, "Relationship"), {
        "Id": "rId1", "Type": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet", "Target": "worksheets/sheet1.xml"
    })
    ET.SubElement(workbook_rels, qn(ns_pkg_rel, "Relationship"), {
        "Id": "rId2", "Type": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles", "Target": "styles.xml"
    })
    content_types = ET.Element(qn(ns_ct, "Types"))
    ET.SubElement(content_types, qn(ns_ct, "Default"), {"Extension": "rels", "ContentType": "application/vnd.openxmlformats-package.relationships+xml"})
    ET.SubElement(content_types, qn(ns_ct, "Default"), {"Extension": "xml", "ContentType": "application/xml"})
    ET.SubElement(content_types, qn(ns_ct, "Override"), {"PartName": "/xl/workbook.xml", "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"})
    ET.SubElement(content_types, qn(ns_ct, "Override"), {"PartName": "/xl/worksheets/sheet1.xml", "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"})
    ET.SubElement(content_types, qn(ns_ct, "Override"), {"PartName": "/xl/styles.xml", "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"})

    def xml_bytes(element):
        return ET.tostring(element, encoding="utf-8", xml_declaration=True)

    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", xml_bytes(content_types))
        archive.writestr("_rels/.rels", xml_bytes(root_rels))
        archive.writestr("xl/workbook.xml", xml_bytes(workbook))
        archive.writestr("xl/_rels/workbook.xml.rels", xml_bytes(workbook_rels))
        archive.writestr("xl/worksheets/sheet1.xml", xml_bytes(sheet))
        archive.writestr("xl/styles.xml", xml_bytes(styles))
    return output.getvalue()


def build_report_html(area_id, report_type="weekly", target_date=None, report_info=None):
    target_date = target_date or date.today()
    info = report_info or report_data(area_id, report_type, target_date)
    area = db.get_area(area_id) or {}
    area_name = area.get("name") or f"Area {area_id}"
    current = info["period_summary"]
    fy = info["fy_summary"]
    trend = info["fy_monthly_summary"]
    records = info["period_records"]
    occurrences = len(records)
    repair = float(records["Repair Time (hr)"].sum()) if not records.empty else 0.0
    average_repair = repair / occurrences if occurrences else 0.0
    top_repair = current.head(5).copy() if not current.empty else current
    logo = _logo_b64() if callable(_logo_b64) else ""
    logo_html = f"<img src='data:image/png;base64,{logo}' style='max-height:42px;max-width:180px;'>" if logo else "<b>SMK-PH</b>"
    trend_html = _monthly_trend_html(trend, target_date)
    return f"""<!doctype html><html><head><meta charset='utf-8'></head>
<body style='margin:0;background:#eef1f4;font-family:Arial,Helvetica,sans-serif;color:#263445;'>
<table width='100%' cellpadding='0' cellspacing='0' style='padding:22px 0;background:#eef1f4;'><tr><td align='center'>
<div style='max-width:900px;background:#fff;border:1px solid #dce3ea;'>
<div style='padding:16px 22px;border-bottom:3px solid {SMK_BLUE};'>{logo_html}</div>
<div style='padding:18px 22px;background:{SMK_BLUE};color:white;font-size:22px;font-weight:bold;'>SMK-PH Cumulative Monthly Downtime Report</div>
<div style='padding:22px;'>
<h2 style='font-size:18px;margin:0 0 8px;'>{escape(area_name)} · {escape(info['label'])}</h2>
<p style='font-size:12px;color:#65758b;'>This is a month-to-date cumulative report. Each scheduled report includes all official downtime records from the first day of the current month through the report date. The Excel attachment contains detailed records for this month only.</p>
<table width='100%' cellpadding='8' cellspacing='0' style='background:#f4f7fb;margin:12px 0;'><tr>
<td><b>{occurrences:,}</b><br><small>Monthly occurrences to date</small></td>
<td><b>{_fmt(repair)}</b><br><small>Total repair time (hr)</small></td>
<td><b>{_fmt(average_repair)}</b><br><small>Average repair / occurrence (hr)</small></td></tr></table>
<h3 style='font-size:16px;color:{SMK_BLUE_DARK};'>Current month-to-date machine summary — repair time basis</h3>
{_table_html(current)}
<h3 style='font-size:15px;color:{SMK_BLUE_DARK};'>Top machine contributors — total repair time</h3>
{_table_html(top_repair)}
<h3 style='font-size:16px;color:{SMK_BLUE_DARK};'>Monthly downtime trend — {escape(info['fy_label'])}</h3>
<p style='font-size:12px;color:#65758b;'>Monthly total repair time is compared across April–March. Occurrence counts are shown beside each month; the current month is highlighted and may be month-to-date.</p>
{trend_html}
<h3 style='font-size:16px;color:{SMK_BLUE_DARK};'>{escape(info['fy_label'])} cumulative summary ({info['fy_start']:%Y-%m-%d} to {info['fy_end']:%Y-%m-%d})</h3>
{_table_html(fy)}
<p style='font-size:11px;color:#8895a5;margin-top:20px;'>Generated {datetime.now():%Y-%m-%d %H:%M}. Excel attachment: current-month downtime details only.</p>
</div></div></td></tr></table></body></html>"""


def _parse_recipients(raw):
    if not raw:
        return []
    return [x.strip() for x in str(raw).replace(";", ",").split(",") if x.strip()]


def send_report(area_id, report_type="weekly", target_date=None, report_now=False):
    """Send the merged cumulative monthly downtime report.

    The scheduler sends on the configured Monday-Friday weekday. Each report
    includes all official records from the first day of that calendar month through target_date and
    attaches an Excel detail sheet for that current month-to-date period only.
    The legacy ``monthly`` argument is accepted for backward compatibility but
    uses the same cumulative monthly format.
    """
    target_date = target_date or date.today()
    settings = db.get_downtime_reporting_settings(area_id) or {}
    to_list = _parse_recipients(settings.get("recipients"))
    cc_list = _parse_recipients(settings.get("cc"))
    start_date, end_date, report_label = period_bounds("weekly", target_date)
    provider_settings = db.get_email_settings() or {}
    provider = provider_settings.get("email_provider") or "gmail"
    area_name = (db.get_area(area_id) or {}).get("name") or f"Area {area_id}"
    subject = f"SMK-PH Cumulative Monthly Downtime - {area_name} - {target_date:%B %Y} through {target_date:%d %b}"
    recipients_text = ", ".join(to_list + cc_list)
    if not to_list:
        message = "No To recipients configured for this Area's official downtime reports."
        db.log_downtime_reporting(area_id, "cumulative_monthly", report_label, provider, subject, recipients_text, "failed", message)
        return False, message
    try:
        info = report_data(area_id, "weekly", target_date)
        html = build_report_html(area_id, "weekly", target_date, report_info=info)
        excel_bytes = build_monthly_detail_xlsx(info["period_records"])
        safe_area = "_".join(str(area_name).strip().split()) or f"Area_{area_id}"
        filename = f"SMK_Downtime_Details_{safe_area}_{target_date:%Y_%m}_MTD.xlsx"
        mail.send_configured_email(
            subject, html, to_list, cc_list, provider_settings,
            attachment_bytes=excel_bytes,
            attachment_filename=filename,
        )
        message = f"Cumulative monthly downtime report accepted by {provider} for {report_label}; Excel contains {len(info['period_records']):,} current-month record(s)."
        db.log_downtime_reporting(area_id, "cumulative_monthly", report_label, provider, subject, recipients_text, "sent", message)
        return True, message
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        db.log_downtime_reporting(area_id, "cumulative_monthly", report_label, provider, subject, recipients_text, "failed", message)
        return False, message

