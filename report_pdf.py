"""SMK-branded PDF exporter for Downtime History.

Downtime is presented as one detail table per Area + Line + Model. The model is
resolved at the alarm-reported timestamp, so separate models on the same line
get separate downtime totals and loss estimates.
"""

from datetime import datetime
from html import escape
from io import BytesIO
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

# Line and Area appear in the section heading. Line ID is an internal key only
# and is never printed in the PDF.
_PDF_COLUMNS = [
    ("Machine", 0.85),
    ("Reported At", 1.0),
    ("Reported By", 0.8),
    ("Time Responded", 1.0),
    ("Downtime (min)", 0.65),
    ("Downtime Details", 1.65),
    ("Action Taken", 1.5),
    ("Start of Repair Time", 1.0),
    ("End of Repair Time", 1.0),
    ("Total Repair Time", 0.75),
    ("Technician", 0.8),
]


def _missing(value):
    if value is None:
        return True
    try:
        return bool(value != value)
    except Exception:
        return False


def _fmt_datetime(val):
    """Format timestamps safely, including pandas NaT/NaN values."""
    if _missing(val):
        return ""
    try:
        if hasattr(val, "strftime"):
            text = val.strftime("%Y-%m-%d %H:%M:%S")
            return "" if text == "NaT" else text
    except (TypeError, ValueError):
        return ""
    text = str(val)
    return "" if text in {"NaT", "nan", "NaN", "None"} else text


def _row_downtime_seconds(row, now=None):
    """Elapsed downtime from alarm report to stop time (or now if ongoing)."""
    now = now or datetime.now()
    start = row.get("Reported At")
    end = row.get("End of Repair Time")
    if _missing(start):
        return 0.0
    if _missing(end):
        end = now
    try:
        return max(0.0, float((end - start).total_seconds()))
    except (TypeError, ValueError, AttributeError):
        return 0.0


def model_metadata_for_event(line_id, at_dt):
    """Resolve the line's model at the exact time the downtime alarm was reported.

    The alarm's reported_at timestamp is the attribution point: it represents
    the model that was interrupted by that downtime occurrence. Model identity,
    ideal cycle time, and pieces-per-count are shared by email and PDF reports.
    """
    if _missing(line_id) or _missing(at_dt):
        return {
            "Model": "Unknown model", "Model ID": None,
            "Ideal Cycle Time Seconds": None, "Pieces Per Count": None,
        }
    try:
        # Import lazily so the PDF formatter has no DB work on import.
        import db
        model = db.current_model(int(line_id), at_dt=at_dt)
    except Exception:
        model = None
    if not model:
        return {
            "Model": "Unknown model", "Model ID": None,
            "Ideal Cycle Time Seconds": None, "Pieces Per Count": None,
        }
    try:
        cycle_time = float(model.get("ideal_cycle_time_seconds") or 0)
    except (TypeError, ValueError):
        cycle_time = 0.0
    try:
        pieces_per_count = max(1, int(model.get("pieces_per_count") or 1))
    except (TypeError, ValueError):
        pieces_per_count = 1
    return {
        "Model": str(model.get("model_name") or "Unknown model"),
        "Model ID": model.get("model_id", model.get("id")),
        "Ideal Cycle Time Seconds": cycle_time,
        "Pieces Per Count": pieces_per_count,
    }


def _line_loss_info(line_id, at_dt, total_seconds, model_info=None):
    """Return estimated loss using the precise model assigned to this group."""
    model_info = model_info or model_metadata_for_event(line_id, at_dt)
    model_name = str(model_info.get("Model") or "Unknown model")
    cycle_time = model_info.get("Ideal Cycle Time Seconds")
    pieces_per_count = model_info.get("Pieces Per Count") or 1
    try:
        cycle_time = float(cycle_time or 0)
        pieces_per_count = max(1, int(pieces_per_count))
    except (TypeError, ValueError):
        cycle_time, pieces_per_count = 0.0, 1
    safe_model_name = escape(model_name)
    if model_name == "Unknown model":
        return model_name, None, (
            "Estimated production loss unavailable because the model at the reported time "
            "could not be identified."
        )
    if cycle_time <= 0:
        return model_name, None, (
            f"Estimated production loss unavailable: {safe_model_name} has no valid ideal cycle time."
        )
    pcs_loss = int(round((float(total_seconds) / cycle_time) * pieces_per_count))
    note = (
        f"Estimated production loss: approximately <b>{pcs_loss:,} PCS</b>, based on "
        f"{safe_model_name} ideal cycle time ({cycle_time:.2f} sec/count × "
        f"{pieces_per_count} PCS/count)."
    )
    return model_name, pcs_loss, note


def build_history_pdf(df, area_label, date_from, date_to, generated_by):
    styles = getSampleStyleSheet()
    cell_style = ParagraphStyle(
        "cell", parent=styles["Normal"], fontSize=6.2, leading=7.4,
    )
    header_style = ParagraphStyle(
        "header", parent=styles["Normal"], fontSize=6.5, leading=7.8,
        textColor=colors.white, fontName="Helvetica-Bold",
    )
    title_style = ParagraphStyle(
        "smk_title", parent=styles["Title"], fontSize=17, leading=20,
        fontName="Helvetica-Bold",
    )
    line_heading_style = ParagraphStyle(
        "line_heading", parent=styles["Heading3"], fontSize=10.2, leading=12.2,
        textColor=colors.HexColor("#1f2937"), spaceBefore=8, spaceAfter=4,
    )
    note_style = ParagraphStyle(
        "line_loss_note", parent=styles["Normal"], fontSize=8.2, leading=10,
        textColor=colors.HexColor("#4b5563"), spaceBefore=3, spaceAfter=10,
    )

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        topMargin=1.0 * cm, bottomMargin=1.0 * cm,
        leftMargin=0.8 * cm, rightMargin=0.8 * cm,
        title="SMK Andon Downtime History Report",
        author="SMK",
    )
    elements = []

    logo_path = Path(__file__).parent / "assets" / "smk_logo.png"
    if logo_path.exists():
        logo = Image(str(logo_path), width=3.8 * cm, height=1.1 * cm, kind="proportional")
        logo.hAlign = "LEFT"
        elements.extend([logo, Spacer(1, 0.12 * cm)])

    elements.append(Paragraph("SMK — Andon Downtime History Report", title_style))
    elements.append(Paragraph(
        f"Area: {escape(str(area_label))} &nbsp;&nbsp;|&nbsp;&nbsp; "
        f"Range: {date_from:%Y-%m-%d} to {date_to:%Y-%m-%d} &nbsp;&nbsp;|&nbsp;&nbsp; "
        f"Generated by {escape(str(generated_by))} on {datetime.now():%Y-%m-%d %H:%M}",
        styles["Normal"],
    ))
    elements.append(Spacer(1, 0.35 * cm))

    # Normalize to a dataframe-like object and show one report-level summary.
    if df is None:
        import pandas as pd
        work_df = pd.DataFrame()
    else:
        work_df = df.copy()
    total_events = len(work_df)
    summary_header = ["Total Occurrences", "Report Range", "Area"]
    summary_row = [str(total_events), f"{date_from:%Y-%m-%d} to {date_to:%Y-%m-%d}", str(area_label)]
    summary_table = Table(
        [[Paragraph(escape(h), header_style) for h in summary_header],
         [Paragraph(escape(v), cell_style) for v in summary_row]],
        hAlign="LEFT", colWidths=[doc.width * 0.18, doc.width * 0.40, doc.width * 0.42],
    )
    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f2937")),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
    ]))
    elements.extend([summary_table, Spacer(1, 0.35 * cm)])

    if total_events == 0:
        elements.append(Paragraph(
            "No downtime occurrences were recorded for this area and date range.", styles["Normal"]
        ))
    else:
        now = datetime.now()
        if "Downtime (min)" not in work_df.columns:
            work_df["Downtime (min)"] = work_df.apply(
                lambda row: _row_downtime_seconds(row, now) / 60.0, axis=1
            )
        if "Line" not in work_df.columns:
            work_df["Line"] = "Unassigned Line"
        if "Area" not in work_df.columns:
            work_df["Area"] = area_label
        if "Line ID" not in work_df.columns:
            work_df["Line ID"] = None

        # Resolve missing model metadata at each occurrence's Reported At time.
        # The metadata remains internal to the PDF grouping and is not added to
        # the user's CSV column list.
        for col in ["Model", "Model ID", "Ideal Cycle Time Seconds", "Pieces Per Count"]:
            if col not in work_df.columns:
                work_df[col] = None
        for idx, row in work_df.iterrows():
            needs_lookup = (
                _missing(row.get("Model"))
                or _missing(row.get("Ideal Cycle Time Seconds"))
                or _missing(row.get("Pieces Per Count"))
            )
            if needs_lookup:
                meta = model_metadata_for_event(row.get("Line ID"), row.get("Reported At"))
                for col, value in meta.items():
                    if _missing(work_df.at[idx, col]):
                        work_df.at[idx, col] = value
            if _missing(work_df.at[idx, "Model"]):
                work_df.at[idx, "Model"] = "Unknown model"

        cols = [(c, w) for c, w in _PDF_COLUMNS if c in work_df.columns]
        col_names = [c for c, _ in cols]
        weight_total = sum(w for _, w in cols) or 1.0
        col_widths = [doc.width * w / weight_total for _, w in cols]

        # One table per Area + Line + Model. Model is resolved at each alarm's
        # reported_at timestamp, so a line running multiple models over a day
        # will get distinct tables and distinct cycle-time-based loss notes.
        group_keys = []
        seen = set()
        for _, row in work_df.iterrows():
            line_id = row.get("Line ID")
            line_name = str(row.get("Line") or "Unassigned Line")
            area_name = str(row.get("Area") or area_label)
            model_id = row.get("Model ID")
            model_name = str(row.get("Model") or "Unknown model")
            key = (
                None if _missing(line_id) else str(line_id),
                area_name,
                line_name,
                None if _missing(model_id) else str(model_id),
                model_name,
            )
            if key not in seen:
                seen.add(key)
                group_keys.append(key)
        group_keys.sort(key=lambda key: (key[1].casefold(), key[2].casefold(), key[4].casefold()))

        for line_id_key, area_name, line_name, model_id_key, model_name in group_keys:
            line_mask = (
                (work_df["Line"].fillna("Unassigned Line").astype(str) == line_name)
                & (work_df["Area"].fillna(area_label).astype(str) == area_name)
                & (work_df["Model"].fillna("Unknown model").astype(str) == model_name)
            )
            if line_id_key is not None:
                line_mask = line_mask & (work_df["Line ID"].astype(str) == line_id_key)
            if model_id_key is not None:
                line_mask = line_mask & (work_df["Model ID"].astype(str) == model_id_key)
            line_df = work_df.loc[line_mask]
            if line_df.empty:
                continue

            total_seconds = sum(
                _row_downtime_seconds(row, now)
                for row in line_df.to_dict(orient="records")
            )
            elements.append(Paragraph(
                f"{escape(area_name)} · {escape(line_name)} · {escape(model_name)} — "
                f"{len(line_df)} occurrence(s)",
                line_heading_style,
            ))
            header_row = [Paragraph(escape(c), header_style) for c in col_names]
            body_rows = []
            for _, row in line_df.iterrows():
                cells = []
                for col_name in col_names:
                    val = row.get(col_name)
                    if col_name in {"Reported At", "Time Responded", "Start of Repair Time", "End of Repair Time"}:
                        val = _fmt_datetime(val)
                    elif col_name == "Downtime (min)":
                        try:
                            val = f"{float(val or 0):.1f}"
                        except (TypeError, ValueError):
                            val = "0.0"
                    elif _missing(val):
                        val = ""
                    cells.append(Paragraph(escape(str(val)), cell_style))
                body_rows.append(cells)

            table = Table([header_row] + body_rows, repeatRows=1, colWidths=col_widths, hAlign="LEFT")
            table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#387DCE")),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.grey),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f3f4f6")]),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]))
            elements.append(table)
            representative = line_df.iloc[0].to_dict()
            model_info = {
                "Model": representative.get("Model"),
                "Model ID": representative.get("Model ID"),
                "Ideal Cycle Time Seconds": representative.get("Ideal Cycle Time Seconds"),
                "Pieces Per Count": representative.get("Pieces Per Count"),
            }
            _model_name, _pcs_loss, loss_note = _line_loss_info(
                line_id_key, representative.get("Reported At"), total_seconds, model_info=model_info
            )
            elements.append(Paragraph(
                f"<b>Line/model total downtime:</b> {total_seconds / 60.0:.1f} min &nbsp;|&nbsp; {loss_note}",
                note_style,
            ))

    def _footer(canvas, doc_):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.drawString(0.8 * cm, 0.55 * cm, "SMK — Andon Downtime History")
        canvas.drawRightString(doc_.pagesize[0] - 0.8 * cm, 0.55 * cm, f"Page {doc_.page}")
        canvas.restoreState()

    doc.build(elements, onFirstPage=_footer, onLaterPages=_footer)
    buf.seek(0)
    return buf.getvalue()
