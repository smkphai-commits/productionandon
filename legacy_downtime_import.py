"""Parser for the legacy monthly RC downtime-monitoring workbook.

The importer reads the XLSX Open XML package with Python's standard library.
It deliberately does not require openpyxl, preventing migration failures when
that optional Excel engine is missing from the Streamlit runtime environment.

The workbook format has one worksheet per month, with the header on Excel row 2:
M/Y, SECTION, DATE, AREA, MACHINE, DOWNTIME DETAILS, ACTION TAKEN,
TOTAL REPAIR TIME, PIC, Remarks.
"""

from datetime import date, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from zipfile import BadZipFile, ZipFile
from xml.etree import ElementTree as ET
import json
import math
import posixpath
import re
import unicodedata


MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
DOC_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
NS = {"m": MAIN_NS, "r": DOC_REL_NS, "pr": PKG_REL_NS}

REQUIRED_COLUMNS = {
    "my", "section", "date", "area", "machine", "downtimedetails",
    "actiontaken", "totalrepairtime", "pic",
}


def _norm(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _clean_text(value):
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    text = str(value).replace("_x000D_", "\n").replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def _parse_date(value):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        # Excel's standard 1900 date system (including its historical leap-year offset).
        try:
            return (datetime(1899, 12, 30) + timedelta(days=float(value))).date()
        except (OverflowError, ValueError):
            return None

    text = str(value).strip()
    if not text:
        return None
    # Prefer unambiguous year-first formats, then common legacy date formats.
    for fmt in (
        "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d",
        "%d-%b-%Y", "%d %b %Y", "%b %d, %Y",
        "%m/%d/%Y", "%d/%m/%Y", "%m-%d-%Y", "%d-%m-%Y",
    ):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _parse_minutes(value):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    try:
        minutes = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(minutes) or minutes <= 0:
        return None
    return round(minutes, 4)


def _make_key(record, duplicate_index=0):
    # Stable across re-uploads, file renames, and row reordering. A repeated
    # identical event in the same monthly sheet remains a separate occurrence.
    payload = {
        "sheet": record["source_sheet"],
        "duplicate_index": int(duplicate_index),
        "date": record["record_date"].isoformat(),
        "area": record["source_area"].casefold(),
        "machine": record["machine_name"].casefold(),
        "details": record["downtime_details"],
        "action": record["action_taken"],
        "minutes": record["repair_minutes"],
        "technician": record["technician_name"],
        "section": record["section"],
        "legacy_month": record["legacy_month"],
        "remarks": record["remarks"],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode("utf-8")).hexdigest()


def _column_index(cell_reference):
    """Convert an Excel cell reference (e.g. AC12) to a zero-based column index."""
    letters = re.match(r"\$?([A-Za-z]+)", str(cell_reference or ""))
    if not letters:
        return None
    value = 0
    for char in letters.group(1).upper():
        value = value * 26 + (ord(char) - ord("A") + 1)
    return value - 1


def _text_from_rich_node(node):
    # Concatenate all text runs in a shared/inline string, preserving rich text.
    return "".join(part.text or "" for part in node.findall(".//m:t", NS))


def _read_shared_strings(archive):
    try:
        root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    return [_text_from_rich_node(item) for item in root.findall("m:si", NS)]


def _resolve_sheet_paths(archive):
    try:
        workbook_root = ET.fromstring(archive.read("xl/workbook.xml"))
        rels_root = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    except KeyError as exc:
        raise ValueError("The uploaded file is not a valid Excel .xlsx workbook (workbook metadata is missing).") from exc
    relationships = {
        relationship.attrib.get("Id"): relationship.attrib.get("Target")
        for relationship in rels_root.findall("pr:Relationship", NS)
    }
    result = []
    for sheet in workbook_root.findall("m:sheets/m:sheet", NS):
        name = sheet.attrib.get("name", "")
        relationship_id = sheet.attrib.get("{" + DOC_REL_NS + "}id")
        target = relationships.get(relationship_id)
        if not name or not target:
            continue
        if target.startswith("/"):
            path = target.lstrip("/")
        else:
            path = posixpath.normpath(posixpath.join("xl", target))
        result.append((name, path))
    if not result:
        raise ValueError("The uploaded workbook does not contain any readable worksheets.")
    return result


def _cell_value(cell, shared_strings):
    cell_type = cell.attrib.get("t")
    if cell_type == "inlineStr":
        inline = cell.find("m:is", NS)
        return _text_from_rich_node(inline) if inline is not None else ""

    value_node = cell.find("m:v", NS)
    if value_node is None or value_node.text is None:
        return None
    raw = value_node.text

    if cell_type == "s":
        try:
            return shared_strings[int(raw)]
        except (ValueError, IndexError) as exc:
            raise ValueError("The workbook contains an invalid shared-string reference.") from exc
    if cell_type == "b":
        return raw == "1"
    if cell_type in ("str", "e"):
        return raw

    # Excel stores dates and ordinary numbers as numeric serials. The importer
    # knows which column is DATE and converts that serial in _parse_date.
    try:
        number = float(raw)
        return int(number) if number.is_integer() else number
    except ValueError:
        return raw


def _read_worksheet_rows(archive, worksheet_path, shared_strings):
    try:
        root = ET.fromstring(archive.read(worksheet_path))
    except KeyError as exc:
        raise ValueError(f"Worksheet XML is missing: {worksheet_path}") from exc
    rows = []
    for fallback_index, row_node in enumerate(root.findall("m:sheetData/m:row", NS), start=1):
        row_number = int(row_node.attrib.get("r") or fallback_index)
        cells = {}
        for cell in row_node.findall("m:c", NS):
            col_index = _column_index(cell.attrib.get("r"))
            if col_index is not None:
                cells[col_index] = _cell_value(cell, shared_strings)
        rows.append((row_number, cells))
    return rows


def _is_blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def parse_legacy_downtime_workbook(file_bytes):
    """Return (valid_records, row_issues, processed_sheets) from an .xlsx upload.

    Uses the standard-library ZIP/XML readers rather than pandas' openpyxl
    engine. This keeps the legacy import working even if openpyxl is absent
    from the Python environment that runs Streamlit.
    """
    if not file_bytes:
        raise ValueError("The uploaded workbook is empty.")

    records = []
    issues = []
    processed_sheets = []
    signature_counts = {}

    try:
        archive_context = ZipFile(BytesIO(file_bytes))
    except BadZipFile as exc:
        raise ValueError("The uploaded file is not a valid .xlsx workbook. Please re-save it from Excel and upload again.") from exc

    with archive_context as archive:
        sheet_paths = _resolve_sheet_paths(archive)
        shared_strings = _read_shared_strings(archive)

        for sheet_name, worksheet_path in sheet_paths:
            try:
                worksheet_rows = _read_worksheet_rows(archive, worksheet_path, shared_strings)
            except Exception as exc:
                issues.append({"Sheet": sheet_name, "Row": "—", "Issue": f"Could not read sheet: {exc}"})
                continue

            # Legacy workbook headers are stored on Excel row 2.
            header_cells = next((cells for row_number, cells in worksheet_rows if row_number == 2), None)
            if header_cells is None:
                continue
            column_lookup = {}
            for col_index, value in header_cells.items():
                normalized = _norm(value)
                if normalized:
                    column_lookup[normalized] = col_index
            if not REQUIRED_COLUMNS.issubset(column_lookup):
                continue
            processed_sheets.append(sheet_name)

            for excel_row, cells in worksheet_rows:
                if excel_row <= 2:
                    continue
                values = {key: cells.get(column_lookup[key]) for key in REQUIRED_COLUMNS}
                if all(_is_blank(value) for value in values.values()):
                    continue

                record_date = _parse_date(values["date"])
                area_name = _clean_text(values["area"])
                machine_name = _clean_text(values["machine"])
                details = _clean_text(values["downtimedetails"])
                action = _clean_text(values["actiontaken"])
                technician = _clean_text(values["pic"])
                minutes = _parse_minutes(values["totalrepairtime"])
                section = _clean_text(values["section"])

                missing = []
                if not record_date:
                    missing.append("valid DATE")
                if not area_name:
                    missing.append("AREA")
                if not machine_name:
                    missing.append("MACHINE")
                if not details:
                    missing.append("DOWNTIME DETAILS")
                if minutes is None:
                    missing.append("positive TOTAL REPAIR TIME (minutes)")
                if missing:
                    issues.append({"Sheet": sheet_name, "Row": excel_row, "Issue": "Missing/invalid " + ", ".join(missing)})
                    continue

                # Convert optional cells using the original header positions.
                remarks_value = cells.get(column_lookup.get("remarks")) if "remarks" in column_lookup else ""
                legacy_month_value = values["my"]
                record = {
                    "source_sheet": str(sheet_name),
                    "source_row": excel_row,
                    "source_area": area_name,
                    "section": section,
                    "legacy_month": _clean_text(legacy_month_value),
                    "remarks": _clean_text(remarks_value),
                    "record_date": record_date,
                    "machine_name": machine_name,
                    "downtime_details": details,
                    "action_taken": action,
                    "repair_minutes": minutes,
                    "technician_name": technician,
                }
                signature = json.dumps({
                    "sheet": record["source_sheet"],
                    "date": record["record_date"].isoformat(),
                    "area": record["source_area"].casefold(),
                    "machine": record["machine_name"].casefold(),
                    "details": record["downtime_details"],
                    "action": record["action_taken"],
                    "minutes": record["repair_minutes"],
                    "technician": record["technician_name"],
                    "section": record["section"],
                    "legacy_month": record["legacy_month"],
                    "remarks": record["remarks"],
                }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                duplicate_index = signature_counts.get(signature, 0)
                signature_counts[signature] = duplicate_index + 1
                record["legacy_import_key"] = _make_key(record, duplicate_index)
                records.append(record)

    if not processed_sheets:
        raise ValueError(
            "No monthly downtime sheets were found. Expected the legacy headers on Excel row 2: "
            "M/Y, SECTION, DATE, AREA, MACHINE, DOWNTIME DETAILS, ACTION TAKEN, TOTAL REPAIR TIME, PIC."
        )
    return records, issues, processed_sheets


def normalize_machine_name(value):
    """Normalize legacy/registered machine labels for safe matching.

    Punctuation (including the legacy '#' marker) is treated as a separator,
    repeated whitespace is collapsed, and numeric tokens are converted to
    their integer form. Thus "Machine #4", "Machine 04", and
    "Machine 4" share the same key without changing the stored display name.
    """
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value)).casefold().strip()
    tokens = re.findall(r"[^\W_]+", text, flags=re.UNICODE)
    normalized_tokens = []
    for token in tokens:
        if token.isdecimal():
            try:
                token = str(int(token))
            except (TypeError, ValueError):
                pass
        normalized_tokens.append(token)
    return " ".join(normalized_tokens)
