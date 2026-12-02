"""
mail.py — builds and sends the daily production-summary email over Gmail's
SMTP relay using an App Password (not the Gmail account password itself —
Google requires 2-Step Verification to be on before an App Password can be
generated: myaccount.google.com/apppasswords).

Same approach as the OEE system's mail.py — only the report content is
different (target vs actual production per line instead of OEE/downtime).

The HTML template shares SMK's corporate blue with the rest of the app
(branding.py) so the daily email looks like it came from the same system
as the dashboards, instead of a generic auto-generated report. The card
layout (white logo strip + blue title banner, centered 820px white card)
mirrors the OEE system's mail.py, since that layout is confirmed to reach
the company's Lotus Notes/Domino mailbox.

DELIVERY / MIME NOTES
---------------------
The corporate logo is embedded as a data URI in the HTML rather than as
an inline image attachment. The Production Summary is intentionally sent
without a file attachment because its downtime details are already in the
message body. Other reporting workflows can still attach Excel/ZIP files.
The Gmail sender builds text/plain + text/html alternatives and wraps any
legitimate file attachment in multipart/mixed, so an attachment is not
misrepresented as an alternative version of the message body.
"""

import smtplib
import mimetypes
import ssl
import base64
from io import BytesIO
from PIL import Image, ImageDraw, ImageFont
from datetime import datetime, timedelta
from html import escape
from html.parser import HTMLParser
from email.message import EmailMessage
from email.policy import SMTP as SMTP_POLICY
from email.utils import formatdate, make_msgid
import pandas as pd

import sched
import report_pdf
import crypto_utils
import db
import metrics
try:
    import outlook_oauth
except ImportError:
    outlook_oauth = None
from branding import SMK_BLUE, SMK_BLUE_DARK, SMK_RED, _logo_b64, LOGO_PATH

# Centered card width, matching the OEE system's mail.py card design.
CARD_WIDTH = 820


def _parse_addr_list(raw: str):
    if not raw:
        return []
    return [a.strip() for a in raw.replace(";", ",").split(",") if a.strip()]


def _fmt_num(v):
    try:
        f = float(v)
        return f"{f:.1f}" if abs(f - round(f)) > 0.05 else f"{int(round(f))}"
    except Exception:
        return "0"


def _load_email_chart_font(size, bold=False):
    """Load an installed Arial-compatible font; never ship font files."""
    if bold:
        candidates = (
            r"C:\Windows\Fonts\arialbd.ttf",
            r"C:\Windows\Fonts\segoeuib.ttf",
            "/usr/share/fonts/truetype/msttcorefonts/Arial_Bold.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        )
    else:
        candidates = (
            r"C:\Windows\Fonts\arial.ttf",
            r"C:\Windows\Fonts\segoeui.ttf",
            "/usr/share/fonts/truetype/msttcorefonts/Arial.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        )
    for font_path in candidates:
        try:
            return ImageFont.truetype(font_path, size=size)
        except (OSError, ValueError):
            continue
    # Streamlit installs Pillow as a dependency. This is only a last-resort
    # fallback for minimal Linux/Windows images without a system TTF font.
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _capacity_chart_png(rows):
    """Render a high-definition email graph with native Arial-style labels.

    Visual treatment follows the original v132 email chart: paired bars,
    clear value labels, full two-hour period/time labels and a readable legend.
    Cumulative plan/actual lines are overlaid on a secondary scale. Text is
    rendered with an installed TrueType font (not the old 5x7 bitmap font).
    """
    if not rows:
        return None

    # Render at 2x the intended email display size for crisp text and lines.
    width, height = 1560, 630
    left, right, top, bottom = 112, 1448, 92, 520
    plot_w, plot_h = right - left, bottom - top
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)

    font_value = _load_email_chart_font(30, bold=True)
    font_cumulative = _load_email_chart_font(22, bold=True)
    font_period = _load_email_chart_font(22, bold=True)
    font_time = _load_email_chart_font(20, bold=False)
    font_legend = _load_email_chart_font(22, bold=True)

    grid = "#e8edf3"
    axis = "#9aa8b7"
    label = "#41607d"
    target_color = "#f39c12"
    actual_color = "#78bdf0"
    cumulative_plan_color = "#2c63a6"
    cumulative_actual_color = "#168a72"

    def text_center(x, y, value, font, fill, anchor="mm"):
        draw.text((int(x), int(y)), str(value), font=font, fill=fill, anchor=anchor)

    # Plot grid and axes, intentionally light like the previous v132 chart.
    for i in range(5):
        y = top + round(plot_h * i / 4)
        draw.line((left, y, right, y), fill=grid, width=2)
    draw.line((left, top, left, bottom), fill=axis, width=2)
    draw.line((right, top, right, bottom), fill=axis, width=2)
    draw.line((left, bottom, right, bottom), fill=axis, width=2)

    period_values = [max(0.0, float(r.get("target") or 0)) for r in rows]
    period_values += [
        max(0.0, float(r.get("actual") or 0))
        for r in rows if r.get("actual") is not None
    ]
    period_max = max(period_values + [1.0]) * 1.22

    cumulative_values = [max(0.0, float(r.get("cumulative_target") or 0)) for r in rows]
    cumulative_values += [
        max(0.0, float(r.get("cumulative_actual") or 0))
        for r in rows if r.get("cumulative_actual") is not None
    ]
    cumulative_max = max(cumulative_values + [1.0]) * 1.18

    count = len(rows)
    centers = [left + round(plot_w * (i + 0.5) / count) for i in range(count)]
    group_space = plot_w / max(count, 1)
    bar_width = max(24, min(54, int(group_space * 0.22)))
    bar_gap = max(8, int(group_space * 0.035))

    # Period bars and large, native-font labels (the v132 visual convention).
    for center, row in zip(centers, rows):
        target = max(0.0, float(row.get("target") or 0))
        target_h = int(round((target / period_max) * plot_h)) if target else 0
        target_y = bottom - target_h
        if target_h:
            draw.rectangle(
                (center - bar_gap // 2 - bar_width, target_y,
                 center - bar_gap // 2 - 1, bottom - 1),
                fill=target_color,
            )
        text_center(center - bar_width / 2 - bar_gap / 2,
                    max(top + 18, target_y - 22), _fmt_num(target),
                    font_value, label)

        actual_value = row.get("actual")
        if actual_value is not None:
            actual = max(0.0, float(actual_value or 0))
            actual_h = int(round((actual / period_max) * plot_h)) if actual else 0
            actual_y = bottom - actual_h
            if actual_h:
                draw.rectangle(
                    (center + bar_gap // 2 + 1, actual_y,
                     center + bar_gap // 2 + bar_width, bottom - 1),
                    fill=actual_color,
                )
            text_center(center + bar_width / 2 + bar_gap / 2,
                        max(top + 18, actual_y - 22), _fmt_num(actual),
                        font_value, label)

    # Cumulative lines use their own scale, matching the Line Board dual axis.
    def cumulative_y(value):
        ratio = min(1.0, max(0.0, float(value or 0) / cumulative_max))
        return bottom - int(round(ratio * plot_h))

    plan_points = [
        (x, cumulative_y(row.get("cumulative_target")))
        for x, row in zip(centers, rows)
    ]
    actual_points = [
        (x, cumulative_y(row.get("cumulative_actual")))
        for x, row in zip(centers, rows)
        if row.get("cumulative_actual") is not None
    ]
    if len(plan_points) >= 2:
        draw.line(plan_points, fill=cumulative_plan_color, width=6, joint="curve")
    if len(actual_points) >= 2:
        # Draw a smooth-looking dotted/dashed actual line without pixel-font artifacts.
        for (x1, y1), (x2, y2) in zip(actual_points, actual_points[1:]):
            dx, dy = x2 - x1, y2 - y1
            distance = max(1.0, (dx * dx + dy * dy) ** 0.5)
            dash_len, gap_len = 15, 10
            cursor = 0.0
            while cursor < distance:
                end = min(distance, cursor + dash_len)
                sx = x1 + dx * (cursor / distance)
                sy = y1 + dy * (cursor / distance)
                ex = x1 + dx * (end / distance)
                ey = y1 + dy * (end / distance)
                draw.line((sx, sy, ex, ey), fill=cumulative_actual_color, width=6)
                cursor += dash_len + gap_len

    # Keep all line markers, but label only the latest cumulative point.
    # The v132-style period bar labels remain the primary per-period data labels;
    # labeling every line point would crowd the bars and time-axis on email clients.
    for x, y in plan_points:
        radius = 9
        draw.ellipse((x-radius, y-radius, x+radius, y+radius),
                     fill="white", outline=cumulative_plan_color, width=5)
    if plan_points:
        x, y = plan_points[-1]
        value = _fmt_num(rows[-1].get("cumulative_target") or 0)
        text_center(x - 18, max(top + 15, y - 26), value,
                    font_cumulative, cumulative_plan_color)

    actual_rows = [r for r in rows if r.get("cumulative_actual") is not None]
    for x, y in actual_points:
        radius = 9
        draw.ellipse((x-radius, y-radius, x+radius, y+radius),
                     fill="white", outline=cumulative_actual_color, width=5)
    if actual_points and actual_rows:
        x, y = actual_points[-1]
        value = _fmt_num(actual_rows[-1].get("cumulative_actual") or 0)
        text_center(x - 18, min(bottom - 10, y + 26), value,
                    font_cumulative, cumulative_actual_color)

    # Clear, full two-hour labels; no abbreviations such as "1ST 2H".
    for center, row in zip(centers, rows):
        period_name = str(row.get("period_name") or "Period")
        start_at = row.get("start")
        end_at = row.get("end") or row.get("full_end")
        # Additional carry-forward periods can have longer names. Reduce only
        # their label size as needed so every period remains readable and separate.
        period_font = font_period
        period_size = 22
        max_period_width = max(70, int(group_space - 12))
        while period_size > 15 and draw.textbbox((0, 0), period_name, font=period_font)[2] > max_period_width:
            period_size -= 1
            period_font = _load_email_chart_font(period_size, bold=True)
        text_center(center, 550, period_name, period_font, label)
        if start_at and end_at:
            time_label = f"{start_at:%H:%M}–{end_at:%H:%M}"
        else:
            time_label = ""
        time_font = font_time
        time_size = 20
        while time_size > 15 and draw.textbbox((0, 0), time_label, font=time_font)[2] > max_period_width:
            time_size -= 1
            time_font = _load_email_chart_font(time_size, bold=False)
        text_center(center, 582, time_label, time_font, label)

    # Legend is rendered as normal HTML (outside the PNG) so its typeface and
    # antialiasing exactly match the email tables and headings.

    # v176 Gmail deliverability: downsample cleanly to 1.4x display width and
    # quantize to a 64-color palette so embedded chart payloads stay compact
    # and well below Gmail's 102 KB clipping / spam-ratio thresholds.
    try:
        resampling = getattr(Image, "Resampling", Image).LANCZOS
        image = image.resize((1040, 420), resampling)
        palette_enum = getattr(Image, "Palette", Image).ADAPTIVE
        image = image.convert("P", palette=palette_enum, colors=64)
    except Exception:
        pass

    output = BytesIO()
    image.save(output, format="PNG", optimize=True, compress_level=9)
    return output.getvalue()


def _oee_calculation_explanation_html(plan, oee_result, at_dt=None):
    """Render a plain-language, value-based explanation of plan OEE.

    Values are taken from metrics.plan_oee so the email shows the same
    Availability and Performance inputs used by the dashboard. This is a
    reporting-only explanation; it does not recalculate OEE independently.
    """
    if not isinstance(oee_result, dict):
        return ""

    availability = oee_result.get("availability")
    performance = oee_result.get("performance")
    if availability is None and performance is None:
        return ""

    def _number(value, digits=2):
        try:
            return f"{float(value or 0):,.{digits}f}"
        except (TypeError, ValueError):
            return f"{0:.{digits}f}"

    availability_rows = oee_result.get("availability_periods") or []
    scheduled_seconds = sum(
        max(0.0, float(row.get("scheduled_elapsed_seconds") or 0.0))
        for row in availability_rows
    )
    ideal_uptime_seconds = max(
        0.0,
        float(oee_result.get("ideal_uptime_seconds")
              or oee_result.get("planned_seconds") or 0.0),
    )
    if scheduled_seconds <= 0 and ideal_uptime_seconds > 0:
        scheduled_seconds = ideal_uptime_seconds + max(
            0.0, float(oee_result.get("planned_downtime_seconds") or 0.0)
        )
    planned_excluded_seconds = max(0.0, scheduled_seconds - ideal_uptime_seconds)

    running_seconds = max(
        0.0, float(oee_result.get("availability_runtime_seconds") or 0.0)
    )
    period_admin_actual_deduction = sum(
        max(0.0, float(row.get("actual_admin_downtime_deducted_seconds") or 0.0))
        for row in availability_rows
    )
    actual_admin_deduction = max(
        0.0,
        float(oee_result.get("actual_admin_downtime_deducted_seconds")
              if oee_result.get("actual_admin_downtime_deducted_seconds") is not None
              else period_admin_actual_deduction),
    )
    setup_andon_loss_seconds = sum(
        max(0.0, float(row.get("combined_running_loss_seconds") or 0.0))
        for row in availability_rows
    )
    period_extension_seconds = sum(
        max(0.0, float(row.get("unscheduled_extension_seconds") or 0.0))
        for row in availability_rows
    )
    unscheduled_extension_seconds = max(
        0.0,
        float(oee_result.get("unscheduled_extension_seconds")
              if oee_result.get("unscheduled_extension_seconds") is not None
              else period_extension_seconds),
    )
    actual_length_calculated = max(
        0.0,
        running_seconds - actual_admin_deduction
        - setup_andon_loss_seconds - unscheduled_extension_seconds,
    )
    actual_length_seconds = max(
        0.0,
        float(oee_result.get("actual_length_seconds")
              if oee_result.get("actual_length_seconds") is not None
              else oee_result.get("operating_seconds") or actual_length_calculated),
    )
    # Starting v170, Availability is uncapped for early starts so only mark
    # as capped if actual_length_seconds was explicitly reduced below calculated.
    was_capped = actual_length_calculated > actual_length_seconds + 0.5

    performance_actual = max(0.0, float(oee_result.get("performance_actual") or 0.0))
    ideal_output = max(0.0, float(oee_result.get("target") or 0.0))
    planned_operation_seconds = max(
        0.0,
        float(oee_result.get("performance_planned_operation_seconds")
              if oee_result.get("performance_planned_operation_seconds") is not None
              else oee_result.get("performance_operating_seconds") or 0.0),
    )
    plan_snapshot = oee_result.get("plan") or plan or {}
    try:
        cycle_seconds = float(plan_snapshot.get("ideal_cycle_time_seconds") or 0.0)
    except (TypeError, ValueError):
        cycle_seconds = 0.0
    try:
        pieces_per_count = max(1, int(plan_snapshot.get("pieces_per_count") or 1))
    except (TypeError, ValueError):
        pieces_per_count = 1

    as_of_label = ""
    as_of_short = ""
    if at_dt:
        try:
            as_of_short = f"{at_dt:%H:%M}"
            as_of_label = f" <span style='font-weight:400;color:#7a8894;'>(as of {as_of_short})</span>"
        except (TypeError, ValueError):
            pass

    # Identify active Period 1 thawing / early-start / changeover context rows.
    thawing_row = next(
        (row for row in availability_rows if row.get("solder_paste_thawing_applied")),
        None,
    )
    thawing_active = bool(
        thawing_row
        or oee_result.get("solder_paste_thawing_applied")
        or plan_snapshot.get("solder_paste_thawing_applied")
    )
    if thawing_active and thawing_row is None:
        thawing_row = next(
            (row for row in availability_rows if row.get("is_first_model_first_period")),
            None,
        )

    th_left = f"padding:5px 8px;text-align:left;font-weight:700;color:{SMK_BLUE_DARK};background:#eef4fa;border-bottom:1px solid #d5e1ef;font-size:10.5px;"
    th_right = f"padding:5px 8px;text-align:right;font-weight:700;color:{SMK_BLUE_DARK};background:#eef4fa;border-bottom:1px solid #d5e1ef;font-size:10.5px;white-space:nowrap;"
    td_label = "padding:5px 8px;text-align:left;color:#243b53;border-bottom:1px solid #e6edf5;white-space:nowrap;"
    td_formula = "padding:5px 8px;text-align:left;color:#486581;border-bottom:1px solid #e6edf5;"
    td_num = "padding:5px 8px;text-align:right;color:#1e293b;border-bottom:1px solid #e6edf5;white-space:nowrap;"

    summary_rows_html = []
    has_availability = ideal_uptime_seconds > 0 and availability is not None
    has_performance = ideal_output > 0 and performance is not None

    if has_availability:
        avail_is_over_100 = float(availability) > 100.05
        avail_bg = "#ecfdf5" if avail_is_over_100 else "#f2f7fc"
        avail_fg = "#14532d" if avail_is_over_100 else "#1e3a5f"
        actual_formula = (
            f"{_number(running_seconds / 60)} min run &minus; "
            f"{_number(actual_admin_deduction / 60)} min planned DT &minus; "
            f"{_number(setup_andon_loss_seconds / 60)} min setup/downtime loss"
        )
        if unscheduled_extension_seconds > 0.5:
            actual_formula += (
                f" &minus; {_number(unscheduled_extension_seconds / 60)} min unscheduled extension"
            )
        if was_capped:
            actual_formula += f" (capped at {_number(actual_length_seconds / 60)} min)"
        summary_rows_html.append(
            "<tr>"
            f"<td style='{td_label}'>Ideal Uptime</td>"
            f"<td style='{td_formula}'>{_number(scheduled_seconds / 60)} min scheduled &minus; "
            f"{_number(planned_excluded_seconds / 60)} min planned DT</td>"
            f"<td style='{td_num}'>{_number(ideal_uptime_seconds / 60)} min</td>"
            "</tr>"
        )
        summary_rows_html.append(
            "<tr>"
            f"<td style='{td_label}'>Actual Length of Run</td>"
            f"<td style='{td_formula}'>{actual_formula}</td>"
            f"<td style='{td_num}'>{_number(actual_length_seconds / 60)} min</td>"
            "</tr>"
        )
        avail_border = "1px solid #c9d9ec" if has_performance else "none"
        summary_rows_html.append(
            f"<tr style='background:{avail_bg};'>"
            f"<td style='padding:6px 8px;text-align:left;font-weight:700;color:{avail_fg};border-bottom:{avail_border};white-space:nowrap;'>Availability</td>"
            f"<td style='padding:6px 8px;text-align:left;color:{avail_fg};border-bottom:{avail_border};'>"
            f"Actual length &divide; Ideal uptime &times; 100 &nbsp;"
            f"({_number(actual_length_seconds / 60)} &divide; {_number(ideal_uptime_seconds / 60)} &times; 100)</td>"
            f"<td style='padding:6px 8px;text-align:right;font-weight:700;color:{avail_fg};border-bottom:{avail_border};white-space:nowrap;'>"
            f"{_number(availability, 1)}%</td>"
            "</tr>"
        )

    if has_performance:
        perf_basis_seconds = (
            planned_operation_seconds if planned_operation_seconds > 0 else actual_length_seconds
        )
        perf_basis_label = "total net run" if unscheduled_extension_seconds > 0.5 else "actual length"
        if cycle_seconds > 0:
            ideal_out_formula = (
                f"{_number(perf_basis_seconds / 60)} min {perf_basis_label} &times; 60 &divide; "
                f"{_number(cycle_seconds, 3)} sec/count &times; {pieces_per_count} PCS/count"
            )
        else:
            ideal_out_formula = "Derived from actual length of run"
        actual_out_note = f"Recorded plan output (as of {as_of_short})" if as_of_short else "Recorded plan output"
        summary_rows_html.append(
            "<tr>"
            f"<td style='{td_label}'>Ideal Output</td>"
            f"<td style='{td_formula}'>{ideal_out_formula}</td>"
            f"<td style='{td_num}'>{_number(ideal_output, 1)} PCS</td>"
            "</tr>"
        )
        summary_rows_html.append(
            "<tr>"
            f"<td style='{td_label}'>Actual Output</td>"
            f"<td style='{td_formula}'>{escape(actual_out_note)}</td>"
            f"<td style='{td_num}'>{_number(performance_actual, 0)} PCS</td>"
            "</tr>"
        )
        summary_rows_html.append(
            "<tr style='background:#f2f7fc;'>"
            "<td style='padding:6px 8px;text-align:left;font-weight:700;color:#1e3a5f;white-space:nowrap;'>Performance</td>"
            "<td style='padding:6px 8px;text-align:left;color:#1e3a5f;'>"
            f"Actual &divide; Ideal output &times; 100 &nbsp;"
            f"({_number(performance_actual, 0)} &divide; {_number(ideal_output, 1)} &times; 100)</td>"
            f"<td style='padding:6px 8px;text-align:right;font-weight:700;color:#1e3a5f;white-space:nowrap;'>{_number(performance, 1)}%</td>"
            "</tr>"
        )

    if not summary_rows_html:
        return ""

    summary_table_html = (
        "<table width='100%' cellpadding='0' cellspacing='0' border='0' "
        "style='width:100%;border-collapse:collapse;background:#ffffff;border:1px solid #dce5f0;"
        "font-size:11px;line-height:16px;'>"
        "<thead><tr>"
        f"<th style='{th_left}width:24%;'>Metric / Step</th>"
        f"<th style='{th_left}'>Formula &amp; Inputs</th>"
        f"<th style='{th_right}width:18%;'>Result</th>"
        "</tr></thead>"
        "<tbody>" + "".join(summary_rows_html) + "</tbody>"
        "</table>"
    )

    # 5-column Period Breakdown table (Period | Scheduled | Planned DT | Ideal Uptime | Actual Length of Run) + Total row
    default_period_ranges = (
        "07:00–09:00",
        "09:00–11:00",
        "11:00–13:00",
        "13:00–15:00",
        "15:00–17:00",
        "17:00–19:40",
    )
    period_rows_html = []
    extension_period_notes = []
    for index, row in enumerate(availability_rows, start=1):
        period_elapsed = max(0.0, float(row.get("scheduled_elapsed_seconds") or 0.0))
        period_ideal = max(0.0, float(row.get("ideal_uptime_seconds") or 0.0))
        period_planned = max(0.0, period_elapsed - period_ideal)
        raw_period_actual = row.get("actual_length_seconds")
        if raw_period_actual is None:
            raw_period_actual = row.get("operating_seconds")
        period_actual_length = max(0.0, float(raw_period_actual or 0.0))
        period_ext_seconds = max(0.0, float(row.get("unscheduled_extension_seconds") or 0.0))
        if period_elapsed <= 0 and period_actual_length <= 0 and period_ext_seconds <= 0:
            continue
        raw_label = str(row.get("period_time_label") or "").strip()
        if not raw_label:
            b_start = row.get("bucket_start")
            b_end = row.get("bucket_end")
            if b_start is not None and b_end is not None:
                try:
                    raw_label = f"{b_start:%H:%M}–{b_end:%H:%M}"
                except (TypeError, ValueError):
                    raw_label = ""
        if not raw_label:
            try:
                p_idx = int(row.get("period") or index) - 1
            except (TypeError, ValueError):
                p_idx = index - 1
            if 0 <= p_idx < len(default_period_ranges):
                raw_label = default_period_ranges[p_idx]
            else:
                raw_label = str(row.get("period_name") or f"Period {row.get('period') or index}")
        base_period_label = raw_label
        if thawing_active and row is thawing_row and "thawing" not in raw_label.lower():
            raw_label = f"{raw_label} (thawing)"
        elif period_elapsed <= 0 and period_ext_seconds > 0.5 and "extension" not in raw_label.lower():
            raw_label = f"{raw_label} (extension)"
        if period_ext_seconds > 0.5:
            extension_period_notes.append(
                f"{_number(period_ext_seconds / 60)} min in {escape(base_period_label)}"
            )
        period_label = escape(raw_label)
        is_row_special = bool(
            (thawing_active and row is thawing_row)
            or row.get("is_changeover_anchored")
            or (period_elapsed <= 0 and period_ext_seconds > 0.5)
        )
        row_bg = "#fff7ed" if (period_elapsed <= 0 and period_ext_seconds > 0.5) else ("#f5f9ff" if is_row_special else "#ffffff")
        ideal_color = SMK_BLUE_DARK
        if period_elapsed <= 0 and period_ext_seconds > 0.5:
            actual_color = "#b91c1c"
        elif period_actual_length < period_ideal - 0.5:
            actual_color = "#b91c1c"
        elif period_actual_length > period_ideal + 0.5:
            actual_color = "#15803d"
        else:
            actual_color = SMK_BLUE_DARK
        period_rows_html.append(
            f"<tr style='background:{row_bg};'>"
            f"<td style='{td_label}'>{period_label}</td>"
            f"<td style='{td_num}'>{_number(period_elapsed / 60)} min</td>"
            f"<td style='{td_num}'>{_number(period_planned / 60)} min</td>"
            f"<td style='{td_num}font-weight:700;color:{ideal_color};'>{_number(period_ideal / 60)} min</td>"
            f"<td style='{td_num}font-weight:700;color:{actual_color};'>{_number(period_actual_length / 60)} min</td>"
            "</tr>"
        )

    period_table_html = ""
    if period_rows_html:
        td_tot = "padding:6px 8px;text-align:right;font-weight:700;color:#1e3a5f;border-top:1px solid #c9d9ec;white-space:nowrap;"
        period_table_html = (
            f"<div style='margin-top:8px;margin-bottom:4px;font-size:10.5px;font-weight:700;color:{SMK_BLUE_DARK};'>"
            "Period Breakdown</div>"
            "<table width='100%' cellpadding='0' cellspacing='0' border='0' "
            "style='width:100%;border-collapse:collapse;background:#ffffff;border:1px solid #dce5f0;"
            "font-size:11px;line-height:16px;'>"
            "<thead><tr>"
            f"<th style='{th_left}width:28%;'>Period</th>"
            f"<th style='{th_right}width:18%;'>Scheduled</th>"
            f"<th style='{th_right}width:18%;'>Planned DT</th>"
            f"<th style='{th_right}width:18%;'>Ideal Uptime</th>"
            f"<th style='{th_right}width:18%;'>Actual Length of Run</th>"
            "</tr></thead>"
            "<tbody>"
            + "".join(period_rows_html)
            + "<tr style='background:#f2f7fc;'>"
            "<td style='padding:6px 8px;text-align:left;font-weight:700;color:#1e3a5f;border-top:1px solid #c9d9ec;'>Total</td>"
            f"<td style='{td_tot}'>{_number(scheduled_seconds / 60)} min</td>"
            f"<td style='{td_tot}'>{_number(planned_excluded_seconds / 60)} min</td>"
            f"<td style='{td_tot}'>{_number(ideal_uptime_seconds / 60)} min</td>"
            f"<td style='{td_tot}'>{_number(actual_length_seconds / 60)} min</td>"
            "</tr>"
            "</tbody>"
            "</table>"
        )

    # Compact structured key-value rows for active special contexts (Thawing / Early Start / Changeover)
    context_rows = []
    if thawing_active:
        if thawing_row:
            raw_admin_pd = max(0.0, float(thawing_row.get("planned_downtime_configured_minutes") or 0.0))
            effective_admin_pd = max(
                0.0,
                float(
                    thawing_row.get("planned_downtime_effective_configured_minutes")
                    if thawing_row.get("planned_downtime_effective_configured_minutes") is not None
                    else raw_admin_pd
                ),
            )
            std_setup = max(0.0, float(thawing_row.get("standard_setup_allowance_minutes") or 0.0))
            fb_allowance = max(0.0, float(thawing_row.get("first_board_allowance_minutes") or 30.0))
            p1_dur = max(0.0, float(thawing_row.get("period_minutes") or 120.0))
            pd_basis = max(0.0, float(thawing_row.get("admin_planned_downtime_basis_minutes") or 60.0))
            mixing_min = max(0.0, float(thawing_row.get("thawing_mixing_minutes") or 20.0))
            thaw_window_min = max(0.0, float(thawing_row.get("thawing_window_minutes") or 10.0))
            p1_elapsed_min = max(0.0, float(thawing_row.get("scheduled_elapsed_seconds") or 0.0) / 60.0)
            p1_pd_elapsed_min = max(
                0.0,
                float(
                    thawing_row.get("admin_planned_downtime_elapsed_minutes")
                    if thawing_row.get("admin_planned_downtime_elapsed_minutes") is not None
                    else p1_elapsed_min
                ),
            )
            p1_prorated_pd = max(0.0, float(thawing_row.get("admin_planned_downtime_seconds") or 0.0) / 60.0)
            p1_ideal_min = max(0.0, float(thawing_row.get("ideal_uptime_seconds") or 0.0) / 60.0)
            thaw_start_at = thawing_row.get("thawing_start_at")
            thaw_end_at = thawing_row.get("thawing_end_at")
            thaw_mix_end_at = thawing_row.get("thawing_mix_end_at")
            thaw_window_start_at = thawing_row.get("thawing_window_start_at")
            thaw_span = (
                f"{thaw_start_at:%H:%M}&ndash;{thaw_end_at:%H:%M}"
                if thaw_start_at and thaw_end_at else "06:00&ndash;08:00"
            )
            mix_span = (
                f"{thaw_end_at:%H:%M}&ndash;{thaw_mix_end_at:%H:%M}"
                if thaw_end_at and thaw_mix_end_at else "08:00&ndash;08:20"
            )
            fb_span = (
                f"{thaw_mix_end_at:%H:%M}&ndash;{thaw_window_start_at:%H:%M}"
                if thaw_mix_end_at and thaw_window_start_at else "08:20&ndash;08:50"
            )
            prod_span = (
                f"{thaw_window_start_at:%H:%M}&ndash;09:00"
                if thaw_window_start_at else "08:50&ndash;09:00"
            )
            setup_detail = (
                f"{_number(p1_dur)} &minus; {_number(std_setup)}m setup &minus; {_number(fb_allowance)}m First Board"
                if (std_setup > 0 or fb_allowance > 0)
                else f"{_number(pd_basis)}m post-setup basis"
            )
            context_rows.append((
                "#eef5fc", "#1d3b5e",
                "Solder Paste Thawing (P1)",
                f"Thaw {thaw_span} (overlaps 07:00&ndash;08:00 setup) &middot; "
                f"{_number(mixing_min)}m mix ({mix_span}) &middot; "
                f"{_number(fb_allowance)}m First Board ({fb_span}) &rarr; "
                f"<b>{_number(thaw_window_min)} min</b> run window ({prod_span})",
            ))
            context_rows.append((
                "#eef5fc", "#1d3b5e",
                "Prorated P1 Planned DT",
                f"Declared <b>{_number(effective_admin_pd)} min</b> ({_number(pd_basis)}m basis: {setup_detail}) "
                f"&times; {_number(p1_pd_elapsed_min)} &divide; {_number(pd_basis)} = <b>{_number(p1_prorated_pd)} min</b> "
                f"&rarr; P1 Ideal = {_number(p1_elapsed_min)} &minus; {_number(p1_prorated_pd)} = <b>{_number(p1_ideal_min)} min</b>",
            ))
        else:
            context_rows.append((
                "#eef5fc", "#1d3b5e",
                "Solder Paste Thawing (P1)",
                "Thaw 06:00&ndash;08:00 &middot; 20.00m mix (08:00&ndash;08:20) &middot; "
                "30.00m First Board (08:20&ndash;08:50) &rarr; <b>10.00 min</b> run window (08:50&ndash;09:00); "
                "declared P1 planned downtime prorated over the post-setup basis.",
            ))

    # v175: Show concrete changeover reference timing and shift-period planned
    # downtime proration for later-schedule plans.
    co_row = next((row for row in availability_rows if row.get("is_changeover_anchored")), None)
    if co_row:
        co_start_at = co_row.get("changeover_start_at")
        co_expected_at = co_row.get("expected_production_start_at")
        co_matrix_min = float(co_row.get("changeover_matrix_allowance_minutes") or 0.0)
        co_fb_min = float(co_row.get("first_board_allowance_minutes") or 0.0)
        co_slot_label = co_row.get("period_time_label") or co_row.get("period_name") or ""
        co_configured_pd = float(co_row.get("planned_downtime_configured_minutes") or 0.0)
        co_period_min = float(co_row.get("period_minutes") or 120.0)
        co_sched_min = float(co_row.get("scheduled_elapsed_seconds") or 0.0) / 60.0
        co_prorated_pd = float(co_row.get("admin_planned_downtime_seconds") or 0.0) / 60.0
        co_ideal_min = float(co_row.get("ideal_uptime_seconds") or 0.0) / 60.0
        if co_start_at and co_expected_at:
            co_slot_suffix = f" ({escape(co_slot_label)} period)" if co_slot_label else ""
            context_rows.append((
                "#f8fafc", "#334e68",
                "Changeover Reference (Later Plan)",
                f"Changeover start <b>{co_start_at:%H:%M:%S}</b> + {_number(co_matrix_min)}m setup/changeover "
                f"+ {_number(co_fb_min)}m First Board &rarr; reference start "
                f"<b>{co_expected_at:%H:%M:%S}</b>{co_slot_suffix}",
            ))
            co_pd_label = f"Prorated Planned DT ({co_slot_label})" if co_slot_label else "Prorated Planned DT"
            context_rows.append((
                "#f8fafc", "#334e68",
                co_pd_label,
                f"Declared <b>{_number(co_configured_pd)} min</b> &times; {_number(co_sched_min)} &divide; "
                f"{_number(co_period_min)} = <b>{_number(co_prorated_pd)} min</b> "
                f"&rarr; Ideal Uptime = {_number(co_sched_min)} &minus; {_number(co_prorated_pd)} = "
                f"<b>{_number(co_ideal_min)} min</b>",
            ))
        else:
            context_rows.append((
                "#f8fafc", "#334e68",
                "Changeover Reference (Later Plan)",
                "Reference production start is Changeover start + setup/changeover allowance + First Board allowance. "
                "Planned downtime is prorated from the shift period containing that expected start time.",
            ))

    # v176: Show explicit unscheduled catch-up extension deduction when the plan
    # ran past its qty-capped scheduled finish time.
    if unscheduled_extension_seconds > 0.5:
        ext_breakdown = " + ".join(extension_period_notes) if extension_period_notes else f"{_number(unscheduled_extension_seconds / 60)} min"
        perf_run_display = planned_operation_seconds if planned_operation_seconds > 0 else (actual_length_seconds + unscheduled_extension_seconds)
        context_rows.append((
            "#fff7ed", "#9a3412",
            "Unscheduled Extension (Overrun)",
            f"<b>{_number(unscheduled_extension_seconds / 60)} min</b> run past scheduled plan end "
            f"({ext_breakdown}) deducted from Availability; full net run "
            f"(<b>{_number(perf_run_display / 60)} min</b>) retained for Performance.",
        ))

    context_table_html = ""
    if context_rows:
        kv_rows_html = []
        for idx, (bg, fg, key_text, val_html) in enumerate(context_rows):
            border_b = "1px solid #dce5f0" if idx < len(context_rows) - 1 else "none"
            kv_rows_html.append(
                f"<tr style='background:{bg};'>"
                f"<td style='padding:5px 8px;width:28%;font-weight:700;color:{fg};"
                f"border-bottom:{border_b};vertical-align:top;white-space:nowrap;'>{escape(key_text)}</td>"
                f"<td style='padding:5px 8px;color:{fg};border-bottom:{border_b};vertical-align:top;'>{val_html}</td>"
                "</tr>"
            )
        context_table_html = (
            f"<div style='margin-top:8px;margin-bottom:4px;font-size:10.5px;font-weight:700;color:{SMK_BLUE_DARK};'>"
            "Applied Schedule Adjustments</div>"
            "<table width='100%' cellpadding='0' cellspacing='0' border='0' "
            "style='width:100%;border-collapse:collapse;background:#ffffff;border:1px solid #dce5f0;"
            "font-size:10.5px;line-height:15px;'>"
            "<tbody>" + "".join(kv_rows_html) + "</tbody>"
            "</table>"
        )

    return (
        "<div style='margin:9px 0 8px;padding:10px 12px;background:#f5f8fb;"
        "border:1px solid #e4eaf1;border-radius:6px;font-family:Arial,Helvetica,sans-serif;"
        "font-size:11px;line-height:16px;color:#334e68;'>"
        f"<div style='font-size:12px;font-weight:700;color:{SMK_BLUE_DARK};margin-bottom:7px;'>"
        f"How Availability and Performance were derived{as_of_label}</div>"
        f"{summary_table_html}{period_table_html}{context_table_html}"
        "</div>"
    )


def _line_capacity_graph_html(line, plan, at_dt, graph_start_at=None, shift_start_at=None, oee_result=None):
    """Render the labeled two-hour email graph without a duplicate data table."""
    if not plan or not plan.get("started_at"):
        return ""
    result = metrics.plan_capacity_rows(
        line["id"], plan, at_dt, graph_start_at=graph_start_at,
        shift_start_at=shift_start_at,
    )
    rows = result.get("rows") or []
    if not rows:
        return ""
    chart_png = _capacity_chart_png(rows)
    chart_html = (
        f"<img src='data:image/png;base64,{base64.b64encode(chart_png).decode('ascii')}' "
        "alt='Two-hour plan and actual bars with value labels and cumulative plan and actual lines' "
        "width='736' style='display:block;width:100%;max-width:736px;height:auto;border:0;'/>"
        if chart_png else ""
    )
    capacity_warning = ""
    if result.get("uncovered_qty", 0) > 0:
        capacity_warning = (
            f"<div style='font-size:11px;color:#41607d;margin-top:5px;'>"
            f"Plan quantity exceeds the time-based ideal target by {int(result['uncovered_qty']):,} PCS. "
            "Targets are based on planned downtime and ideal cycle time; no extra target is carried into the final period.</div>"
        )
    insight = metrics.plan_capacity_insight(plan, result, at_dt=at_dt)
    insight_text = insight.get("message") if insight else f"Production started at {plan['started_at']:%H:%M:%S}."
    # The older one-line first-period note described only target capacity and
    # could be mistaken for the Availability / Performance calculation. For
    # OEE-enabled plans, replace it with the actual metrics.plan_oee inputs and
    # formulas. Retain the capacity note for planning-only lines.
    oee_explanation_html = _oee_calculation_explanation_html(plan, oee_result, at_dt)
    first_period_note = result.get("first_period_adjustment_note")
    capacity_note_html = (
        f"<div style='font-size:11px;color:#41607d;margin:2px 0 6px;'>{escape(first_period_note)}</div>"
        if first_period_note and not oee_explanation_html else ""
    )
    insight_color = {
        "behind": "#b42318", "ahead": "#15803d", "on_track": "#41607d",
    }.get((insight or {}).get("state"), "#41607d")
    return (
        f"<div style='margin:8px 0 18px;padding:10px 8px 6px;border-top:1px solid #e4eaf1;'>"
        f"<div style='font-weight:600;color:{SMK_BLUE_DARK};margin-bottom:3px;'>📊 Planned-downtime / ideal-cycle target vs actual</div>"
        f"<div style='font-size:11px;color:#41607d;margin-bottom:5px;'>"
        f"Plan total: {int(result.get('planned_qty') or 0):,} PCS · "
        f"Target allocated: {int(result.get('allocated_qty') or 0):,} PCS · "
        f"Time-based capacity: {int(result.get('theoretical_capacity_total') or 0):,} PCS</div>"
        f"<div style='font-size:12px;font-weight:600;color:{insight_color};margin-bottom:7px;'>"
        f"{escape(insight_text)}</div>"
        f"{capacity_note_html}"
        "<div style='font-family:Arial,Helvetica,sans-serif;font-size:13px;color:#41607d;"
        "line-height:22px;margin:8px 0 6px;white-space:normal;'>"
        "<span style='display:inline-block;width:13px;height:9px;background:#f39c12;vertical-align:middle;margin-right:5px;'></span>"
        "<span style='margin-right:16px;'>Plan target</span>"
        "<span style='display:inline-block;width:13px;height:9px;background:#78bdf0;vertical-align:middle;margin-right:5px;'></span>"
        "<span style='margin-right:16px;'>Actual output</span>"
        "<span style='display:inline-block;width:24px;border-top:3px solid #2c63a6;vertical-align:middle;margin-right:5px;'></span>"
        "<span style='margin-right:16px;'>Cumulative plan</span>"
        "<span style='display:inline-block;width:24px;border-top:3px dashed #168a72;vertical-align:middle;margin-right:5px;'></span>"
        "<span>Cumulative actual</span></div>"
        f"{oee_explanation_html}{chart_html}{capacity_warning}</div>"
    )

def _plan_capacity_graphs_html(line, plans, fallback_at_dt=None, shift_start_at=None, oee_results_by_plan=None):
    """Render one graph per started plan. The first plan is fixed at 07:00;
    subsequent models use First Board start within the fixed shift slots.
    """
    fallback_at_dt = fallback_at_dt or datetime.now()
    shift_start_at = shift_start_at or db.production_shift_start(fallback_at_dt)
    started_plans = [
        p for p in (plans or [])
        if str(p.get("status") or "pending").lower() in ("active", "done") and p.get("started_at")
    ]
    first_plan = min(
        started_plans,
        key=lambda item: (item.get("started_at"), int(item.get("seq") or 0), int(item.get("id") or 0)),
    ) if started_plans else None
    first_plan_id = first_plan.get("id") if first_plan else None
    chunks = []
    for plan in plans or []:
        status = str(plan.get("status") or "pending").lower()
        if status not in ("active", "done") or not plan.get("started_at"):
            continue
        is_first_shift_model = plan.get("id") == first_plan_id
        graph_at_dt = plan.get("completed_at") or fallback_at_dt
        oee_result = (oee_results_by_plan or {}).get(plan.get("id"))
        graph = _line_capacity_graph_html(
            line, plan, graph_at_dt,
            graph_start_at=shift_start_at if is_first_shift_model else None,
            shift_start_at=shift_start_at,
            oee_result=oee_result,
        )
        if not graph:
            continue
        line_label = escape(str(line.get("name") or "—"))
        model_label = escape(str(plan.get("model_name") or "—"))
        sequence_label = escape(str(plan.get("seq") or "—"))
        status_label = "Completed" if status == "done" else "Running"
        chunks.append(
            "<tr><td colspan='8' style='padding:0 10px;'>"
            "<div style='padding:8px 0 2px;'>"
            f"<div style='font-size:12px;font-weight:700;color:{SMK_BLUE_DARK};'>"
            f"{line_label} · Plan #{sequence_label} · {model_label} · {status_label}</div>"
            f"{graph}"
            "</div></td></tr>"
        )
    return "".join(chunks)


def _wrap(inner_html, preheader=""):
    """Centered white card on a light-gray canvas — same frame as the OEE
    system's mail.py, so both daily emails look like they come from the
    same system. Hidden display:none preheader divs are omitted (v176) to
    avoid Gmail / corporate anti-spam hidden-text penalties."""
    return f"""<!doctype html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="margin:0;padding:0;background:#eef1f4;font-family:Arial,Helvetica,sans-serif;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef1f4;padding:24px 0;">
    <tr>
      <td align="center">
        <table role="presentation" width="{CARD_WIDTH}" cellpadding="0" cellspacing="0"
               style="background:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e4e7eb;">
          {inner_html}
        </table>
        <p style="font-size:11px;color:#9aa5b1;text-align:center;margin:16px 0 0;">
          Automated message from the SMK Production + Andon Monitoring System — please do not reply directly to this email.
        </p>
      </td>
    </tr>
  </table>
</body>
</html>"""


def _mail_header(subtitle, for_date):
    """White logo strip + blue title banner — same treatment as the OEE
    system's mail.py header. The logo is always inlined as a base64 data:
    URI (never a MIME attachment) so the message carries no attachment for
    a corporate mail gateway to quarantine."""
    logo_html = (
        f'<img src="data:image/png;base64,{_logo_b64()}" alt="SMK" height="26" style="display:block;" />'
        if LOGO_PATH.exists() else
        f'<div style="font-family:Arial,Helvetica,sans-serif;font-weight:700;color:{SMK_BLUE};font-size:18px;">SMK</div>'
    )
    return f"""
    <tr>
      <td style="background:#ffffff;padding:16px 32px;border-bottom:3px solid {SMK_BLUE};">
        {logo_html}
      </td>
    </tr>
    <tr>
      <td style="background:{SMK_BLUE};padding:24px 32px;">
        <div style="font-family:Arial,Helvetica,sans-serif;color:#ffffff;font-size:20px;font-weight:700;">
          🏭 Daily Production Summary
        </div>
        <div style="font-family:Arial,Helvetica,sans-serif;color:#DCE9FA;font-size:13px;margin-top:4px;">
          {subtitle}
        </div>
      </td>
    </tr>"""


def _section_title(text, accent=SMK_BLUE):
    return (f"<tr><td style='padding:24px 32px 8px;'>"
            f"<div style='font-family:Arial,Helvetica,sans-serif;font-size:14px;font-weight:700;"
            f"color:#1f2937;border-left:4px solid {accent};padding-left:10px;'>{text}</div></td></tr>")


def _table_card(header_cells, body_rows_html, max_width="100%"):
    """Rounded/bordered table container with a solid-blue header row.

    Header entries may optionally include a width percentage as a third item.
    This is used for the First Board table to keep Downtime Derivation compact
    and give Operator Remarks more room without changing other email tables.
    """
    heads_parts = []
    has_explicit_widths = False
    for header in header_cells:
        label, right = header[0], header[1]
        width = header[2] if len(header) > 2 else None
        width_style = f"width:{width};" if width else ""
        has_explicit_widths = has_explicit_widths or bool(width)
        heads_parts.append(
            f"<td style='padding:10px 10px;background:{SMK_BLUE};color:#fff;font-size:11px;"
            f"text-transform:uppercase;letter-spacing:.04em;font-family:Arial,Helvetica,sans-serif;"
            f"{width_style}{'text-align:right;' if right else ''}'>{label}</td>"
        )
    heads = "".join(heads_parts)
    layout_style = "table-layout:fixed;" if has_explicit_widths else ""
    return (
        f"<tr><td style='padding:0 32px 24px;'>"
        f"<table role='presentation' width='{max_width}' cellpadding='0' cellspacing='0' "
        f"style='border:1px solid #eef1f4;border-radius:8px;overflow:hidden;border-collapse:collapse;{layout_style}'>"
        f"<tr>{heads}</tr>{body_rows_html}</table></td></tr>"
    )


def _defect_row(code, description, qty, zebra, is_top):
    bg = "#fef6e7" if is_top else ("#f8fafc" if zebra else "#ffffff")
    code_html = escape(str(code or "—"))
    desc_html = escape(str(description)) if description else "<span style=\'color:#9aa5b1;\'>No description on file</span>"
    badge = ' <span style="font-size:10px;background:#dc2626;color:#fff;padding:2px 6px;border-radius:10px;margin-left:6px;">TOP</span>' if is_top else ""
    return f"""
        <tr>
          <td style="padding:10px 16px;background:{bg};font-size:13px;font-weight:700;color:#1f2937;font-family:Arial,Helvetica,sans-serif;border-bottom:1px solid #eef1f4;">{code_html}{badge}</td>
          <td style="padding:10px 16px;background:{bg};font-size:13px;color:#5b6472;font-family:Arial,Helvetica,sans-serif;border-bottom:1px solid #eef1f4;">{desc_html}</td>
          <td style="padding:10px 16px;background:{bg};font-size:13px;font-weight:700;color:#dc2626;font-family:Arial,Helvetica,sans-serif;text-align:center;border-bottom:1px solid #eef1f4;">{int(qty or 0):,}</td>
        </tr>"""


_DOWNTIME_EMAIL_HEADERS = [
    ("Machine Name & Number", False, "18%"),
    ("Downtime Details", False, "24%"),
    ("Action Taken", False, "26%"),
    ("Start of Repair Time", False, "11%"),
    ("Total Repair Time", True, "10%"),
    ("Technician", False, "11%"),
]


def _duration_minutes_label(seconds):
    """Format an elapsed duration using minutes and seconds only."""
    seconds = max(0, int(seconds or 0))
    whole_minutes, remainder_seconds = divmod(seconds, 60)
    if remainder_seconds:
        return f"{whole_minutes} min {remainder_seconds} sec"
    return f"{whole_minutes} min"


def _first_board_downtime_derivation(actual_seconds, planned_downtime_minutes, started_at=None,
                                     confirmed_at=None, result="ok", ongoing=False):
    """Explain First Board overrun with all duration units expressed in minutes."""
    planned_seconds = max(0, int(planned_downtime_minutes or 0)) * 60
    if actual_seconds is None:
        return "Awaiting confirmation; excess downtime not finalized"

    actual_seconds = max(0, int(actual_seconds))
    actual_label = _duration_minutes_label(actual_seconds)
    planned_label = _duration_minutes_label(planned_seconds)
    excess_seconds = max(0, actual_seconds - planned_seconds)
    result_key = str(result or "pending").strip().lower()

    if ongoing or result_key != "ok" or not confirmed_at:
        if excess_seconds:
            return (
                f"Elapsed {actual_label} − {planned_label} planned downtime = "
                f"current excess {_duration_minutes_label(excess_seconds)}; "
                "awaiting final OK confirmation"
            )
        remaining = max(0, planned_seconds - actual_seconds)
        return (
            f"Elapsed {actual_label} of {planned_label} planned downtime; "
            f"{_duration_minutes_label(remaining)} planned downtime remaining"
        )

    if excess_seconds <= 0:
        return f"{actual_label} total − {planned_label} planned downtime = no excess downtime"

    interval_text = ""
    if started_at:
        try:
            excess_start = started_at + timedelta(seconds=planned_seconds)
            interval_text = f"; downtime interval {excess_start:%H:%M:%S}–{confirmed_at:%H:%M:%S}"
        except (TypeError, ValueError):
            interval_text = ""

    return (
        f"{actual_label} total − {planned_label} planned downtime = "
        f"{_duration_minutes_label(excess_seconds)} excess{interval_text}"
    )


def _changeover_downtime_derivation(actual_seconds, planned_downtime_minutes,
                                    stopped_at=None, done_at=None, ongoing=False):
    """Explain changeover overrun with all duration units expressed in minutes."""
    if actual_seconds is None:
        return "Awaiting Changeover Done; excess downtime not finalized"

    actual_seconds = max(0, int(actual_seconds))
    planned_seconds = max(0, int(planned_downtime_minutes or 0)) * 60
    excess_seconds = max(0, actual_seconds - planned_seconds)
    actual_label = _duration_minutes_label(actual_seconds)
    planned_label = _duration_minutes_label(planned_seconds)

    if ongoing or not done_at:
        if excess_seconds:
            interval_text = ""
            if stopped_at:
                try:
                    excess_start = stopped_at + timedelta(seconds=planned_seconds)
                    excess_end = stopped_at + timedelta(seconds=actual_seconds)
                    interval_text = f"; excess interval {excess_start:%H:%M:%S}–{excess_end:%H:%M:%S}"
                except (TypeError, ValueError):
                    pass
            return (
                f"Elapsed {actual_label} − {planned_label} planned downtime = "
                f"current excess {_duration_minutes_label(excess_seconds)}{interval_text}; "
                "awaiting Changeover Done"
            )
        remaining = max(0, planned_seconds - actual_seconds)
        return (
            f"Elapsed {actual_label} of {planned_label} planned downtime; "
            f"{_duration_minutes_label(remaining)} planned downtime remaining"
        )

    if excess_seconds <= 0:
        return f"{actual_label} total − {planned_label} planned downtime = no excess downtime"

    interval_text = ""
    if stopped_at:
        try:
            excess_start = stopped_at + timedelta(seconds=planned_seconds)
            interval_text = f"; downtime interval {excess_start:%H:%M:%S}–{done_at:%H:%M:%S}"
        except (TypeError, ValueError):
            interval_text = ""
    return (
        f"{actual_label} total − {planned_label} planned downtime = "
        f"{_duration_minutes_label(excess_seconds)} excess{interval_text}"
    )


def _format_repair_start_timestamp(value):
    """Format the actual repair-start timestamp for daily email tables."""
    if not value:
        return "—"
    try:
        return value.strftime("%d %b %H:%M")
    except (AttributeError, TypeError, ValueError):
        return str(value)


def _format_downtime_repair_time(start_at, end_at, now=None, ongoing=False):
    """Return repair elapsed time in the same format for official and Andon rows."""
    if not start_at:
        return "—"
    now = now or datetime.now()
    effective_end = end_at or (now if ongoing else None)
    if not effective_end:
        return "—"
    try:
        minutes = max(0.0, (effective_end - start_at).total_seconds() / 60.0)
    except (TypeError, ValueError, AttributeError):
        return "—"
    label = f"{minutes:.1f} min"
    return f"Ongoing · {label}" if ongoing and not end_at else label


def _is_system_generated_downtime(record):
    """Return True for auto-generated First Board / Changeover excess rows."""
    if not record:
        return False
    raw_system_flag = record.get("system_generated")
    machine_name_for_group = str(record.get("machine_name") or "")
    auto_source = str(record.get("auto_source") or "").strip().lower()
    return (
        raw_system_flag is True
        or raw_system_flag == 1
        or str(raw_system_flag or "").strip().lower() in {"1", "true", "yes"}
        or machine_name_for_group.strip().casefold() == "system - line process"
        or auto_source in {"first_board", "changeover"}
    )


def _render_downtime_tables(records, line_modes, source, now=None):
    """Render detail tables using identical columns, widths, and alignment for official and Andon data.

    Production/OEE lines are split by the model active when each stop was
    reported. Lines with neither planning nor OEE enabled get one consolidated
    table per line, regardless of model changes.
    """
    now = now or datetime.now()
    grouped = {}

    for record in records or []:
        line_id = record.get("line_id")
        if line_id is None:
            continue
        try:
            line_id = int(line_id)
        except (TypeError, ValueError):
            continue

        # Automatic setup downtime must follow the plan that triggered it,
        # not the model active at the overrun-start timestamp. First Board
        # downtime starts before formal production; timestamp lookup therefore
        # often resolves the previous model. list_system_generated_downtime_for_report
        # supplies the authoritative plan-linked model for these events.
        is_system_generated = _is_system_generated_downtime(record)

        # Automatic First Board / Changeover allowance-excess events remain
        # stored in Raw Andon and continue feeding the OEE Availability and
        # Performance calculations. They are intentionally omitted from the
        # email's technician Andon detail table and Andon summary bar because
        # the Andon section displays machine Andon downtime only.
        if source == "andon" and is_system_generated:
            continue

        # Default to model-based grouping if line settings cannot be resolved;
        # this is safer than silently combining production-model records.
        use_model_group = line_modes.get(line_id, True)
        reported_at = record.get("reported_at")
        if use_model_group:
            attributed_model_id = record.get("attributed_model_id")
            attributed_model_name = record.get("attributed_model_name")
            if is_system_generated and attributed_model_name:
                model_name = str(attributed_model_name)
                model_id = attributed_model_id
            else:
                model_info = report_pdf.model_metadata_for_event(line_id, reported_at)
                model_name = str((model_info or {}).get("Model") or "Unknown model")
                model_id = (model_info or {}).get("Model ID")
            model_key = str(model_id) if model_id is not None else model_name.casefold()
        else:
            model_name = ""
            model_key = "__line_only__"

        area_name = str(record.get("area_name") or "—")
        line_name = str(record.get("line_name") or "—")
        group_key = (area_name.casefold(), line_name.casefold(), line_id, model_key)
        group = grouped.setdefault(group_key, {
            "area_name": area_name,
            "line_name": line_name,
            "model_name": model_name,
            "uses_model": use_model_group,
            "records": [],
        })

        if source == "official":
            repair_start = record.get("repair_start_at") or record.get("time_responded")
            repair_end = record.get("repair_end_at")
            repair_time = _format_downtime_repair_time(repair_start, repair_end, now=now)
        else:
            repair_start = record.get("start_at")
            repair_end = record.get("stop_at")
            repair_time = _format_downtime_repair_time(
                repair_start,
                repair_end,
                now=now,
                ongoing=(not repair_end and str(record.get("stage") or "").lower() == "in_progress"),
            )
        # Auto-generated setup/First Board downtime has no technician repair
        # start; its event start is a downtime timestamp, not a repair timestamp.
        if is_system_generated:
            repair_start = None
            repair_time = "—"
        repair_start_label = _format_repair_start_timestamp(repair_start)

        machine_name = str(record.get("machine_name") or "—")
        # System-generated First Board / changeover downtime is associated with
        # a hidden SYSTEM - LINE PROCESS machine for database traceability. In
        # the email's Machine & Number column, show the actual line instead of
        # exposing that internal placeholder machine name.
        if is_system_generated:
            machine_label = line_name if line_name and line_name != "—" else machine_name
        else:
            # The current machines schema stores the registered machine label
            # in machines.name and has no separate machine-number column.
            # Support a future returned machine_number field without exposing
            # the database primary key.
            machine_number = record.get("machine_number")
            if machine_number not in (None, ""):
                machine_label = f"{machine_name} · {machine_number}"
            else:
                machine_label = machine_name

        group["records"].append({
            "reported_at": reported_at,
            "machine": machine_label,
            "details": str(record.get("downtime_details") or "—"),
            "action": str(record.get("action_taken") or "—"),
            "repair_start": repair_start_label,
            "repair_time": repair_time,
            "technician": "System Generated" if record.get("system_generated") else str(record.get("technician_name") or "—"),
        })

    html = ""
    ordered_groups = sorted(
        grouped.values(),
        key=lambda g: (
            g["area_name"].casefold(),
            g["line_name"].casefold(),
            g["model_name"].casefold() if g["uses_model"] else "",
        ),
    )
    for group in ordered_groups:
        title = f"{escape(group['area_name'])} · {escape(group['line_name'])}"
        if group["uses_model"]:
            title += f" · {escape(group['model_name'] or 'Unknown model')}"
        body_rows = ""
        sorted_records = sorted(
            group["records"],
            key=lambda r: (r.get("reported_at") is None, r.get("reported_at") or datetime.min),
        )
        for idx, row in enumerate(sorted_records):
            bg = "#f8fafc" if idx % 2 else "#ffffff"
            def cell(value, width, align=None, bold=False, nowrap=False):
                safe = escape(str(value or "—")).replace("\n", "<br>")
                alignment = f"text-align:{align};" if align else ""
                weight = "font-weight:700;" if bold else ""
                wrap_style = "white-space:nowrap;" if nowrap else "word-break:break-word;"
                return (
                    f"<td style='width:{width};padding:8px 9px;background:{bg};border-bottom:1px solid #eef1f4;"
                    f"font-size:11px;line-height:16px;color:#334155;vertical-align:top;{alignment}{weight}{wrap_style}'>{safe}</td>"
                )
            body_rows += (
                "<tr>"
                + cell(row["machine"], "18%", bold=True)
                + cell(row["details"], "24%")
                + cell(row["action"], "26%")
                + cell(row["repair_start"], "11%", nowrap=True)
                + cell(row["repair_time"], "10%", align="right", nowrap=True)
                + cell(row["technician"], "11%")
                + "</tr>"
            )
        html += (
            f"<tr><td style='padding:0 32px 7px;font-family:Arial,Helvetica,sans-serif;"
            f"font-size:13px;font-weight:700;color:#1f2937;'>{title}</td></tr>"
            + _table_card(_DOWNTIME_EMAIL_HEADERS, body_rows)
        )

    if not html:
        label = "No Official Downtime Reports were submitted for this date." if source == "official" else "No Andon downtime occurrences recorded for this area/date."
        empty_row = (
            f"<tr><td colspan='6' style='padding:10px;color:#888;"
            f"font-family:Arial,Helvetica,sans-serif;font-size:11px;'>{escape(label)}</td></tr>"
        )
        html = _table_card(_DOWNTIME_EMAIL_HEADERS, empty_row)
    return html


def build_summary_html(for_date=None, embed_logo_as_data_uri=True, area_id=None):
    """Builds the daily summary HTML. The logo is always inlined as a
    base64 data: URI (matching the OEE system's mail.py) so the message
    never carries a MIME image attachment — see the module docstring for
    why that matters for delivery to the Lotus Notes/Domino mailbox.
    `embed_logo_as_data_uri` is kept only for backward compatibility with
    any external caller; the logo is now always embedded as a data URI
    regardless of its value."""
    for_date = for_date or datetime.now().date()
    date_from = datetime.combine(for_date, datetime.min.time())
    date_to = datetime.combine(for_date, datetime.max.time())
    # Repair any missing First Board overrun event written by earlier builds
    # that used INSERT IGNORE. This backfill is idempotent and preserves the
    # original audit timestamps/remarks, while also making Availability see it.
    db.ensure_first_board_downtime_events_for_report(
        area_id=area_id, start_at=date_from,
        end_at=date_to + timedelta(microseconds=1),
    )
    downtime_events = db.list_events(area_id=area_id, date_from=date_from, date_to=date_to, limit=5000)
    # Include automatic setup intervals that overlap the report day even when
    # the overrun began before midnight. Merge with the ordinary date query by ID.
    automatic_events = db.list_system_generated_downtime_for_report(
        area_id=area_id, start_at=date_from,
        end_at=date_to + timedelta(microseconds=1), limit=5000,
    )
    event_by_id = {int(event["id"]): event for event in downtime_events if event.get("id") is not None}
    for event in automatic_events:
        if event.get("id") is not None:
            event_by_id[int(event["id"])] = event
    downtime_events = sorted(
        event_by_id.values(),
        key=lambda event: event.get("reported_at") or datetime.min,
        reverse=True,
    )
    # Official reports include Engineer-approved Andon records, pending/approved
    # manual submissions, and explicitly labeled legacy imports. Raw Andon
    # events are still retained in their separate Andon section for audit.
    manual_downtime_records = db.list_official_downtime_records(
        area_id=area_id,
        approval_status=["approved", "pending", "legacy_imported"],
        source_type=["manual", "andon", "legacy"],
        date_from=date_from,
        date_to=date_to,
        limit=5000,
    )
    area_record = db.get_area(area_id) if area_id is not None else None
    area_name = (area_record or {}).get("name") or "All Areas"

    active_lines = db.list_all_active_lines_today(for_date)
    if area_id is not None:
        active_lines = [line for line in active_lines if int(line.get("area_id") or 0) == int(area_id)]
    now = datetime.now()
    # For today's live summary, respect Admin's current availability setting.
    # Historical dates retain their daily activation snapshot even if a line
    # has since been deactivated in Admin.
    if for_date == now.date():
        active_lines = [line for line in active_lines if bool(line.get("active", 1))]
    if for_date == now.date():
        report_shift_start = db.production_shift_start(now)
    else:
        report_shift_start = datetime.combine(for_date, datetime.min.time()).replace(hour=db.PRODUCTION_SHIFT_START_HOUR)

    # Keep all active lines for the Andon/downtime report. Plan-related tables
    # use planning-enabled lines, plus any disabled line that already has a
    # plan in this production shift so historical/current work is not hidden.
    planning_lines = []
    for line in active_lines:
        has_shift_plan = bool(db.list_plans_for_shift(
            line["id"], report_shift_start, include_cancelled=False
        ))
        if bool(line.get("planning_enabled", 1)) or has_shift_plan:
            planning_lines.append(line)

    # For today's email/preview, use the exact live snapshot used by the Main
    # Dashboard so the current-hour ideal-cycle-time efficiency is identical.
    # Historical dates continue to use the closed daily snapshot.
    if for_date == now.date():
        snaps = [metrics.line_today_snapshot(l) for l in planning_lines]
    else:
        snaps = [metrics.line_date_snapshot(l, for_date) for l in planning_lines]

    rows_html = ""
    graph_html = ""

    for l, snap in zip(planning_lines, snaps):
        # Keep every non-cancelled plan from this 07:00 production shift in
        # the summary. Hourly graphs are rendered separately for every plan
        # that actually started, using completed_at for completed plans.
        plans_for_email = db.list_plans_for_shift(
            l["id"], report_shift_start, include_cancelled=False
        )
        active = db.active_plan_for_shift(l["id"], report_shift_start)
        if not plans_for_email:
            rows_html += (
                f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;'>{l['area_name']}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{l['name']}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>—</td>"
                f"<td style='padding:6px 10px;text-align:right;border-bottom:1px solid #eee;'>—</td>"
                f"<td style='padding:6px 10px;text-align:right;border-bottom:1px solid #eee;'>—</td>"
                f"<td style='padding:6px 10px;text-align:right;border-bottom:1px solid #eee;'>—</td>"
                f"<td style='padding:6px 10px;text-align:right;border-bottom:1px solid #eee;'>—</td>"
                f"<td style='padding:6px 10px;text-align:right;border-bottom:1px solid #eee;'>—</td></tr>"
            )
            continue

        plan_oee_results = {}
        for p in plans_for_email:
            status = (p.get("status") or "pending").lower()
            started_at = p.get("started_at")
            plan_target = int(p.get("planned_qty") or 0)
            plan_actual = int(metrics.plan_actual(l["id"], p, at_dt=(p.get("completed_at") or now))) if started_at else 0
            plan_eff = metrics.plan_efficiency(l["id"], p, at_dt=(p.get("completed_at") or now)) if started_at else None
            current = snap.get("current") if (active and p.get("id") == active.get("id") and for_date == now.date()) else None
            hourly_eff = current.get("efficiency") if current else None
            plan_oee = metrics.plan_oee(l["id"], p, at_dt=(p.get("completed_at") or now)) if bool(l.get("oee_enabled")) and started_at else None
            if plan_oee and p.get("id") is not None:
                plan_oee_results[p.get("id")] = plan_oee
            oee_label = (f"{plan_oee['oee']:.1f}% (A {plan_oee['availability']:.1f} / P {plan_oee['performance']:.1f} / Q {plan_oee['quality']:.1f})" if plan_oee and plan_oee.get('oee') is not None else "—")
            status_label = "Running" if status == "active" else ("Completed" if status == "done" else "Planned")
            plan_label = f"#{p['seq']} · {p['model_name']} · {plan_actual:,}/{plan_target:,} PCS <span style='color:#888;font-size:0.85em;'>({status_label})</span>"
            rows_html += (
                f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;'>{l['area_name']}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{l['name']}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{plan_label}</td>"
                f"<td style='padding:6px 10px;text-align:right;border-bottom:1px solid #eee;'>{plan_target:,}</td>"
                f"<td style='padding:6px 10px;text-align:right;border-bottom:1px solid #eee;'>{plan_actual:,}</td>"
                f"<td style='padding:6px 10px;text-align:right;border-bottom:1px solid #eee;'>{f'{hourly_eff:.0f}%' if hourly_eff is not None else '—'}</td>"
                f"<td style='padding:6px 10px;text-align:right;border-bottom:1px solid #eee;'>{f'{plan_eff:.0f}%' if plan_eff is not None else '—'}</td>"
                f"<td style='padding:6px 10px;text-align:right;border-bottom:1px solid #eee;'>{oee_label}</td></tr>"
            )

        # Keep the target-vs-actual hourly output graph for each production
        # plan, including completed plans from earlier in the same shift.
        graph_html += _plan_capacity_graphs_html(
            l, plans_for_email, now, shift_start_at=report_shift_start,
            oee_results_by_plan=plan_oee_results,
        )

    # Include defect summaries for every plan that actually ran during the
    # current production day (07:00-to-07:00 shift): the currently active plan
    # and plans completed earlier in the same shift. Each plan/model gets its
    # own table so defects from a previous model are retained after changeover,
    # without mixing them into the currently running model's totals. Historical
    # report dates intentionally do not add this live-day defect section.
    defect_summary_sections = ""
    if for_date == now.date():
        for l in planning_lines:
            plans_today = db.list_plans_for_shift(
                l["id"], report_shift_start, include_cancelled=False
            )
            for plan in plans_today:
                plan_status = (plan.get("status") or "").lower()
                # Pending plans have not produced yet and should not appear.
                if plan_status not in ("active", "done") or not plan.get("started_at"):
                    continue

                defect_rows = db.defect_summary_for_plan_and_model(
                    plan["id"], plan["model_id"]
                )
                escaped_line = escape(str(l.get("name") or "—"))
                escaped_model = escape(str(plan.get("model_name") or "—"))
                plan_seq = escape(str(plan.get("seq") or "—"))
                is_running = plan_status == "active"
                status_label = "Running" if is_running else "Completed"
                status_color = "#15803d" if is_running else "#64748b"
                table_rows = ""
                total_defects = 0
                for idx, d in enumerate(defect_rows):
                    qty = int(d.get("total_qty") or 0)
                    total_defects += qty
                    table_rows += _defect_row(
                        d.get("defect_code"),
                        d.get("description"),
                        qty,
                        zebra=(idx % 2 == 1),
                        is_top=(idx == 0),
                    )
                if not table_rows:
                    table_rows = "<tr><td colspan='3' style='padding:10px;color:#888;'>No defects logged for this model/plan during today's production shift.</td></tr>"

                defect_summary_sections += f"""
                    <tr><td style="padding:0 32px 10px;">
                      <div style="font-family:Arial,Helvetica,sans-serif;font-size:13px;font-weight:700;color:#1f2937;">
                        {escaped_line} · Plan #{plan_seq} · {escaped_model}
                        <span style="display:inline-block;font-size:10px;font-weight:700;color:#fff;background:{status_color};padding:3px 7px;border-radius:10px;margin-left:7px;vertical-align:middle;">{status_label}</span>
                        <span style="font-size:12px;color:#7a8894;font-weight:400;margin-left:10px;">Total defects: {total_defects:,}</span>
                      </div>
                    </td></tr>
                    {_table_card(
                        [("Defect Code", False), ("Description", False), ("Qty", True)],
                        table_rows,
                    )}
                """

    if not rows_html:
        rows_html = "<tr><td colspan='8' style='padding:10px;color:#888;'>No lines were activated for this date.</td></tr>"

    # Both email downtime sources use the same detail-table layout. The
    # grouping rule is line-specific: planning/OEE lines are split by model at
    # reported_at; Andon-only lines (both flags disabled) get one table per line.
    line_modes = {}
    for configured_line in db.list_lines():
        try:
            configured_line_id = int(configured_line.get("id"))
        except (TypeError, ValueError):
            continue
        line_modes[configured_line_id] = bool(
            configured_line.get("planning_enabled", 1)
            or configured_line.get("oee_enabled", 0)
        )

    now_for_downtime = datetime.now()
    # Machine Andon summary strictly excludes system-generated First Board /
    # Changeover allowance-excess events so Total downtime / MTTR / counts match
    # the machine Andon detail table. Setup excess remains stored in the DB and
    # deducted in OEE Availability calculations.
    machine_andon_events = [
        event for event in (downtime_events or [])
        if not _is_system_generated_downtime(event)
    ]
    andon_total_downtime_seconds = 0.0
    andon_total_repair_seconds = 0.0
    andon_active_count = 0
    andon_approved_count = 0
    andon_raw_closed_count = 0
    for event in machine_andon_events:
        reported_at = event.get("reported_at")
        start_at = event.get("start_at")
        stop_at = event.get("stop_at")
        stage = str(event.get("stage") or "").strip().lower()
        effective_end = stop_at or now_for_downtime
        try:
            if reported_at and effective_end:
                andon_total_downtime_seconds += max(
                    0.0, (effective_end - reported_at).total_seconds()
                )
        except (TypeError, ValueError, AttributeError):
            pass
        try:
            if start_at and effective_end:
                andon_total_repair_seconds += max(
                    0.0, (effective_end - start_at).total_seconds()
                )
        except (TypeError, ValueError, AttributeError):
            pass
        if stage in ("open", "in_progress"):
            andon_active_count += 1
        elif stage == "approved":
            andon_approved_count += 1
        elif stage == "raw_closed":
            andon_raw_closed_count += 1
    andon_total_downtime_minutes = andon_total_downtime_seconds / 60.0
    andon_mttr_minutes = (
        (andon_total_repair_seconds / 60.0) / len(machine_andon_events)
        if machine_andon_events else 0.0
    )

    downtime_sections_html = _render_downtime_tables(
        machine_andon_events, line_modes, source="andon", now=now_for_downtime
    )
    official_downtime_tables_html = _render_downtime_tables(
        manual_downtime_records, line_modes, source="official", now=now_for_downtime
    )

    official_downtime_total_minutes = 0.0
    official_repair_total_minutes = 0.0
    official_pending_count = 0
    for record in manual_downtime_records:
        reported_at = record.get("reported_at")
        repair_start_at = record.get("repair_start_at") or record.get("time_responded")
        repair_end_at = record.get("repair_end_at")
        try:
            if reported_at and repair_end_at:
                official_downtime_total_minutes += max(
                    0.0, (repair_end_at - reported_at).total_seconds() / 60.0
                )
        except (TypeError, ValueError, AttributeError):
            pass
        try:
            if repair_start_at and repair_end_at:
                official_repair_total_minutes += max(
                    0.0, (repair_end_at - repair_start_at).total_seconds() / 60.0
                )
        except (TypeError, ValueError, AttributeError):
            pass
        if str(record.get("approval_status") or "pending").lower() == "pending":
            official_pending_count += 1

    changeover_records = [(l, c) for l in planning_lines for c in db.changeovers_for_range(l["id"], date_from, date_to)]
    first_board_records = [(l, r) for l in planning_lines for r in db.list_first_board_5_for_range(l["id"], date_from, date_to)]
    completed_changeovers = [c for _, c in changeover_records if c.get("duration_seconds") is not None]
    avg_changeover_min = (sum(c.get("duration_seconds") or 0 for c in completed_changeovers) / max(1, len(completed_changeovers))) / 60
    changeover_rows_html = ""
    changeover_report_now = datetime.now()
    for l, c in changeover_records:
        stopped_at = c.get("stopped_at")
        done_at = c.get("changeover_done_at")
        done = done_at.strftime("%H:%M:%S") if done_at else "—"
        started = c.get("production_started_at").strftime("%H:%M:%S") if c.get("production_started_at") else "—"
        from_name = c.get("from_model_name")
        to_name = c.get("to_model_name")
        # Older changeover rows may have plan IDs but no joined names in the
        # returned record. Resolve them explicitly as a defensive fallback.
        if not from_name and c.get("from_plan_id"):
            fp = db.get_plan(c["from_plan_id"])
            from_name = fp.get("model_name") if fp else None
        if not to_name and c.get("to_plan_id"):
            tp = db.get_plan(c["to_plan_id"])
            to_name = tp.get("model_name") if tp else None
        from_label = escape(from_name or "—")
        to_label = escape(to_name or "—")
        operator_remarks = escape(str(c.get("operator_remarks") or "—")).replace("\n", "<br>")
        actual_changeover_seconds = c.get("duration_seconds")
        is_changeover_ongoing = False
        if actual_changeover_seconds is None and stopped_at and not done_at and for_date == changeover_report_now.date():
            actual_changeover_seconds = max(0, int((changeover_report_now - stopped_at).total_seconds()))
            is_changeover_ongoing = True
        changeover_duration = (
            _duration_minutes_label(actual_changeover_seconds) + (" (ongoing)" if is_changeover_ongoing else "")
            if actual_changeover_seconds is not None else "—"
        )
        stopped_label = stopped_at.strftime("%H:%M:%S") if stopped_at else "—"
        changeover_rows_html += (
            f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;width:10%;'>{escape(str(l['name']))}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;width:20%;word-break:break-word;'>{from_label} → {to_label}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;width:12%;white-space:nowrap;'>{stopped_label}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;width:10%;white-space:nowrap;'>{done}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;width:12%;white-space:nowrap;'>{started}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;width:12%;text-align:right;white-space:nowrap;'>{changeover_duration}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;width:24%;white-space:normal;word-break:break-word;'>{operator_remarks}</td></tr>"
        )
    if not changeover_rows_html:
        changeover_rows_html = "<tr><td colspan='7' style='padding:10px;color:#888;'>No production changeovers recorded.</td></tr>"

    first_board_rows_html = ""
    for l, r in first_board_records:
        started_at = r.get("first_board_5_started_at")
        confirmed_at = r.get("first_board_5_confirmed_at")
        started = started_at.strftime("%H:%M:%S") if started_at else "—"
        confirmed = confirmed_at.strftime("%H:%M:%S") if confirmed_at else "—"
        actual_duration_seconds = r.get("first_board_5_duration_seconds")
        if actual_duration_seconds is not None:
            actual_duration_seconds = max(0, int(actual_duration_seconds))
            duration = _duration_minutes_label(actual_duration_seconds)
        elif started_at and for_date == datetime.now().date() and not confirmed_at:
            actual_duration_seconds = max(0, int((datetime.now()-started_at).total_seconds()))
            duration = _duration_minutes_label(actual_duration_seconds) + " (ongoing)"
        else:
            duration = "—"
        result_label = (r.get("first_board_5_result") or "pending").upper()
        plan_label = f"#{r['seq']} · {r.get('model_name') or '—'}"
        remarks = (r.get("first_board_5_remarks") or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
        if not remarks:
            remarks = "—"
        first_board_rows_html += (
            f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee;width:10%;'>{escape(str(l['name']))}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;width:18%;'>{escape(plan_label)}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;width:10%;white-space:nowrap;'>{started}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;width:10%;white-space:nowrap;'>{confirmed}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;width:12%;text-align:right;white-space:nowrap;'>{duration}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;width:10%;white-space:normal;word-break:break-word;'>{escape(result_label)}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #eee;width:30%;white-space:normal;word-break:break-word;'>{remarks}</td></tr>"
        )
    if not first_board_rows_html:
        first_board_rows_html = "<tr><td colspan='7' style='padding:10px;color:#888;'>No 1st Board / 1st 5 confirmations recorded.</td></tr>"

    mail_subtitle = f"{area_name} · {for_date:%A, %B %d, %Y}" if area_id is not None else f"{for_date:%A, %B %d, %Y}"
    inner = _mail_header(mail_subtitle, for_date)

    inner += _section_title("By area / line")
    if not rows_html:
        rows_html = "<tr><td colspan='8' style='padding:10px;color:#888;'>No production-planning-enabled lines were active for this Area/date.</td></tr>"
    inner += _table_card(
        [("Area", False), ("Line", False), ("Plan", False), ("Target", True),
         ("Actual", True), ("This hour Performance", True), ("Current plan Performance", True), ("OEE (A/P/Q)", True)],
        rows_html + graph_html,
    )

    if defect_summary_sections:
        inner += _section_title("🔍 Defect summary — models run during today's production shift", accent=SMK_RED)
        inner += defect_summary_sections

    inner += _section_title("🔄 Production changeovers")
    inner += f"""
    <tr><td style="padding:0 32px 8px;">
      <div style="font-family:Arial,Helvetica,sans-serif;font-size:13px;color:#5b6472;">
        <b>Total changeovers:</b> {len(changeover_records)} &nbsp;·&nbsp;
        <b>Average completed changeover:</b> {avg_changeover_min:.1f} min
      </div>
    </td></tr>"""
    inner += _table_card(
        [("Line", False, "10%"), ("From → To", False, "20%"), ("Changeover start", False, "12%"), ("Done", False, "10%"),
         ("Production start", False, "12%"), ("Duration (minutes)", True, "12%"),
         ("Operator remarks", False, "24%")],
        changeover_rows_html,
    )

    inner += _section_title("🧪 1st Board / 1st 5 confirmations")
    inner += _table_card(
        [("Line", False, "10%"), ("Plan / Model", False, "18%"), ("Started", False, "10%"),
         ("Confirmed", False, "10%"), ("Duration (minutes)", True, "12%"),
         ("Result", False, "10%"), ("Operator remarks", False, "30%")],
        first_board_rows_html,
    )

    inner += _section_title("Downtime Reports", accent=SMK_RED)
    inner += f"""
    <tr><td style="padding:0 32px 8px;">
      <div style="font-family:Arial,Helvetica,sans-serif;font-size:12px;color:#5b6472;">
        <b>Official reports:</b> {len(manual_downtime_records):,} &nbsp;·&nbsp;
        <b>Total downtime:</b> {official_downtime_total_minutes:.1f} min &nbsp;·&nbsp;
        <b>Total repair time:</b> {official_repair_total_minutes:.1f} min &nbsp;·&nbsp;
        <b>Pending Engineer approval:</b> {official_pending_count:,}
      </div>
    </td></tr>"""
    inner += official_downtime_tables_html

    inner += _section_title("Andon downtime", accent=SMK_RED)
    inner += f"""
    <tr><td style="padding:0 32px 8px;">
      <div style="font-family:Arial,Helvetica,sans-serif;font-size:12px;color:#5b6472;">
        <b>Total downtime:</b> {andon_total_downtime_minutes:.1f} min &nbsp;·&nbsp;
        <b>Average repair time (MTTR):</b> {andon_mttr_minutes:.1f} min &nbsp;·&nbsp;
        <b>Still active / unresolved:</b> {andon_active_count:,} &nbsp;·&nbsp;
        <b>Engineer-approved:</b> {andon_approved_count:,} &nbsp;·&nbsp;
        <b>Raw Andon closed (no Engineer approval):</b> {andon_raw_closed_count:,}
      </div>
    </td></tr>"""
    inner += downtime_sections_html

    html = _wrap(inner, preheader=f"Daily production summary for {for_date:%Y-%m-%d}")
    return html, for_date


class _EmailPlainTextExtractor(HTMLParser):
    """Create a clean, spam-filter-friendly plain-text alternative from HTML.

    v176: Collapses nested layout tables cleanly so `text/plain` never emits
    repeated `|  |  |` delimiter noise from nested OEE / card tables.
    """

    _BLOCK_TAGS = {
        "address", "article", "br", "div", "footer", "h1", "h2", "h3",
        "h4", "header", "li", "ol", "p", "section", "tr", "ul",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("script", "style", "head", "svg"):
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag in self._BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append("\t")
        elif tag == "img":
            alt = dict(attrs).get("alt")
            if alt:
                self.parts.append(f" [{alt}] ")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style", "head", "svg") and self._skip_depth:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag in self._BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append("\t")

    def handle_data(self, data):
        if not self._skip_depth and data:
            self.parts.append(data)


def _html_to_plain_text(html_body):
    """Return a clean plain-text version without CSS/JavaScript or pipe noise."""
    parser = _EmailPlainTextExtractor()
    try:
        parser.feed(str(html_body or ""))
        parser.close()
        raw = "".join(parser.parts)
    except Exception:
        raw = str(html_body or "")
    cleaned_lines = []
    for line in raw.replace("\r", "").split("\n"):
        cells = [" ".join(c.split()) for c in line.split("\t")]
        cells = [c for c in cells if c]
        if cells:
            cleaned_lines.append(" | ".join(cells))
    cleaned = "\n".join(cleaned_lines)
    return cleaned or "SMK Production Summary. Please view this message in an HTML-capable email client."


def _smtp_send_message(msg, sender_email, app_password, all_recipients):
    """Submit a standards-compliant MIME message through Gmail SMTP.

    A successful SMTP submission means Gmail accepted the message for
    processing; it is not an end-to-end recipient inbox delivery receipt.
    """
    if not all_recipients:
        raise ValueError("No recipient addresses configured.")

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as server:
        server.ehlo()
        server.starttls(context=ssl.create_default_context())
        server.ehlo()
        server.login(sender_email, app_password)
        refused = server.send_message(
            msg, from_addr=sender_email, to_addrs=all_recipients
        )
        if refused:
            details = "; ".join(
                f"{addr}: SMTP {code} "
                f"{message.decode(errors='replace') if isinstance(message, bytes) else message}"
                for addr, (code, message) in refused.items()
            )
            raise RuntimeError(f"Gmail SMTP refused recipient(s): {details}")
    return str(msg.get("Message-ID") or "")


def send_email(subject, html_body, to_list, cc_list, sender_email, app_password, attachment_bytes=None, attachment_filename=None):
    """Send a standards-compliant email and require provider acceptance.

    Body alternatives are ordered plain text first, HTML second. If another
    report legitimately includes a file, EmailMessage wraps the alternatives
    and file in multipart/mixed. Production Summary calls this without an
    attachment; its Andon details remain in the HTML/plain-text body.
    """
    all_recipients = [x.strip() for x in (list(to_list or []) + list(cc_list or [])) if str(x).strip()]
    if not all_recipients:
        raise ValueError("No recipient addresses configured.")
    if not sender_email:
        raise ValueError("Gmail sender address is not configured.")

    sender_domain = sender_email.rsplit("@", 1)[-1].strip().lower() if "@" in sender_email else None
    msg = EmailMessage(policy=SMTP_POLICY)
    msg["Subject"] = subject
    msg["From"] = sender_email
    msg["To"] = ", ".join([x.strip() for x in (to_list or []) if str(x).strip()])
    if cc_list:
        msg["Cc"] = ", ".join([x.strip() for x in cc_list if str(x).strip()])
    msg["Date"] = formatdate(localtime=True)
    # v176 Gmail deliverability: never forge a @gmail.com Message-ID or emit a
    # custom X-Mailer bot header. Let smtp.gmail.com assign its own authentic
    # Message-ID for Gmail accounts so outbound abuse filters do not flag/block it.
    if sender_domain and sender_domain not in ("gmail.com", "googlemail.com"):
        msg["Message-ID"] = make_msgid(domain=sender_domain)

    plain_body = _html_to_plain_text(html_body)
    msg.set_content(plain_body, subtype="plain", charset="utf-8")
    msg.add_alternative(str(html_body or ""), subtype="html", charset="utf-8")

    if attachment_bytes is not None:
        filename = attachment_filename or "SMK_attachment.bin"
        guessed_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        if filename.lower().endswith(".xlsx"):
            guessed_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        maintype, subtype = guessed_type.split("/", 1)
        msg.add_attachment(
            bytes(attachment_bytes), maintype=maintype, subtype=subtype,
            filename=filename,
        )

    message_id = _smtp_send_message(msg, sender_email, app_password, all_recipients)
    id_note = f"Message-ID: {message_id}" if message_id else "Message-ID assigned by Gmail SMTP"
    return (
        f"Gmail SMTP accepted all configured recipients ({id_note}). "
        "This confirms provider acceptance, not final inbox delivery."
    )


def test_smtp_connection():
    """Verify the known-good Gmail STARTTLS transport without sending."""
    settings = db.get_email_settings()
    if not settings or not settings.get("sender_email") or not settings.get("app_password_encrypted"):
        return False, "Email settings are not fully configured yet."
    try:
        app_password = crypto_utils.decrypt(settings["app_password_encrypted"])
    except Exception as e:
        return False, f"Could not decrypt stored app password: {e}"
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(settings["sender_email"], app_password)
            code, message = server.noop()
        text = message.decode(errors="replace") if isinstance(message, bytes) else str(message)
        return True, f"Gmail SMTP authentication successful (STARTTLS/587; NOOP {code}: {text})."
    except smtplib.SMTPAuthenticationError as e:
        detail = e.smtp_error.decode(errors="replace") if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
        return False, f"Gmail rejected the login. SMTP {e.smtp_code}: {detail}"
    except (smtplib.SMTPException, OSError) as e:
        return False, f"Could not connect/authenticate with Gmail SMTP: {type(e).__name__}: {e}"

def send_test_email(area_id=None):
    settings = db.get_email_settings() or {}
    provider = (settings.get("email_provider") or "gmail").lower()
    if provider.startswith("outlook") or provider in ("microsoft graph", "microsoft"):
        if not settings.get("outlook_client_id"):
            return False, "Outlook Client ID is not configured."
    elif not settings.get("sender_email") or not settings.get("app_password_encrypted"):
        return False, "Gmail settings are not fully configured."

    if area_id is not None:
        routing = db.get_area_email_settings(area_id) or {}
        to_list = _parse_addr_list(routing.get("recipients") or "")
        cc_list = _parse_addr_list(routing.get("cc") or "")
        area_name = routing.get("area_name") or f"Area {area_id}"
    else:
        routing = settings
        to_list = _parse_addr_list(settings.get("recipients") or "")
        cc_list = _parse_addr_list(settings.get("cc") or "")
        area_name = "All Areas"
    if not to_list:
        return False, "No To recipients configured for this area."

    send_time = datetime.now()
    used_date = send_time.date()
    html, used_date = build_summary_html(used_date, area_id=area_id)
    # Production Summary is self-contained: Andon downtime details are already
    # included in the email body, so do not attach a duplicate downtime PDF.
    subject = f"SMK-PH Daily Production Summary - {area_name} - {send_time:%Y-%m-%d %H:%M}"
    try:
        result = send_configured_email(subject, html, to_list, cc_list, settings)
        provider_note = str(result) if result else "Provider returned no tracking reference."
        msg = f"Test email submission accepted for {area_name}: {', '.join(to_list)}. Subject: {subject}. {provider_note}"
        db.log_email_send("manual_test", provider, subject, ", ".join(to_list + cc_list), "accepted", msg)
        return True, msg
    except Exception as e:
        msg = f"Test email failed: {type(e).__name__}: {e}"
        db.log_email_send("manual_test", provider, subject, ", ".join(to_list + cc_list), "failed", msg)
        return False, msg

def send_daily_summary(for_date=None, send_time=None, area_id=None):
    """Send a daily summary using one area's recipients and schedule.

    The authenticated provider/account remains global. ``area_id`` controls
    only the scoped report data, recipients, CC and the area label in subject.
    ``area_id=None`` is retained for legacy/manual callers.
    """
    settings = db.get_email_settings() or {}
    if area_id is not None:
        routing = db.get_area_email_settings(area_id) or {}
        to_list = _parse_addr_list(routing.get("recipients") or "")
        cc_list = _parse_addr_list(routing.get("cc") or "")
        area_name = routing.get("area_name") or f"Area {area_id}"
    else:
        routing = settings
        to_list = _parse_addr_list(settings.get("recipients") or "")
        cc_list = _parse_addr_list(settings.get("cc") or "")
        area_name = "All Areas"
    if not to_list:
        return False, f"No recipients configured for {area_name}."
    send_dt = send_time or datetime.now()
    used_date = for_date or send_dt.date()
    html, used_date = build_summary_html(used_date, area_id=area_id)
    # Production Summary is self-contained: Andon downtime details are already
    # included in the email body, so do not attach a duplicate downtime PDF.
    subject = f"SMK-PH Daily Production Summary - {area_name} - {send_dt:%Y-%m-%d %H:%M}"
    try:
        result = send_configured_email(subject, html, to_list, cc_list, settings)
        return True, f"Outbound provider accepted the Production Summary for {area_name}: {', '.join(to_list)}. {result}"
    except Exception as e:
        return False, f"Email send failed for {area_name}: {type(e).__name__}: {e}"

def send_configured_email(subject, html_body, to_list, cc_list, settings, attachment_bytes=None, attachment_filename=None):
    """Send through the provider selected in Admin > Mail Alerts."""
    provider = (settings.get("email_provider") or "gmail").strip().lower()
    if provider in ("outlook", "outlook.com", "microsoft graph", "microsoft"):
        client_id = (settings.get("outlook_client_id") or "").strip()
        if not client_id:
            raise RuntimeError("Outlook Client ID is not configured. Open Admin > Mail Alerts and connect Outlook.")
        if outlook_oauth is None:
            raise RuntimeError("Outlook support module is missing. Reinstall the complete package.")
        return outlook_oauth.send_mail(client_id, to_list, cc_list, subject, html_body, attachment_bytes=attachment_bytes, attachment_filename=attachment_filename)
    if not settings.get("sender_email") or not settings.get("app_password_encrypted"):
        raise RuntimeError("Gmail sender/App Password is not configured.")
    pwd=crypto_utils.decrypt(settings["app_password_encrypted"])
    return send_email(subject, html_body, to_list, cc_list, settings["sender_email"], pwd, attachment_bytes, attachment_filename)
