"""
Parse a TTPOST express-consignment Excel template and turn it into a manifest.

The TTPOST template ("Express Consignments Worksheet") looks like:

    Row 1: header "EXPRESS CONSIGNMENTS WORKSHEET"
    Row 2: subtitle "NON-COMMERCIAL CONSIGNMENTS"
    Row 3: A=cargo reporter, J=master waybill number
    Row 5: A=VAT no, I=freight
    Row 7: banner "SECTION 2"
    Row 8: banner "DETAILS OF ALL HOUSE WAYBILLS ISSUED..."
    Row 9: column headers (LINE NO. AWB | HAWB | SHIPPER | NAME OF IMPORTER | DESCRIPTION OF GOODS | NO. OF PKGS | WEIGHT | THN | RATE | COST | FREIGHT | CUSTOMS VALUE | DUTY | OPT | VAT | TOTAL TAXES)
    Row 10+: data rows. Each row has:
        A: line no (1, 2, 3, ...)
        B: HAWB
        C: shipper
        D: importer
        E: description
        F: packages
        G: weight
        H: THN (USUALLY EMPTY — the broker uses Stallion to classify)
        J: cost (USD)
        K: freight (often empty)

The parser:
    1. Extracts the manifest header (master waybill, cargo reporter, VAT no.)
    2. Iterates data rows from the first row after the column-headers row
    3. Reads every row to the end of the sheet; rows it can't use are listed, not dropped
    4. Returns a structured dict ready for courier_service.create_manifest + add_line_with_auto_thn

This module does NOT create manifests — it only parses. The route handler
calls courier_service to actually create the manifest with auto-classified THNs.
"""
from __future__ import annotations

import io
import re
from typing import Any, Dict, List, Optional, Tuple

from openpyxl import load_workbook

from .extraction_service import parse_amount
from .upload_guard import decoding


# ── Helpers ──────────────────────────────────────────────────────────────────


def _to_str(v: Any) -> str:
    if v is None:
        return ""
    return str(v).strip()


def _count(cell: Any, label: str, row: int, default: float, warnings: List[str]) -> float:
    """Packages or weight. Neither is taxed, so a bad one is pointed out rather than refused."""
    if _to_str(cell.value) == "":
        return default
    n = parse_amount(cell.value)
    if n is None or n < 0:
        warnings.append(f"Row {row}: {label} “{str(cell.value)[:40]}” could not be used. {default:g} was entered instead.")
        return default
    return n


def _money_problem(value: Any, label: str) -> Optional[str]:
    if _to_str(value) == "":
        return None
    n = parse_amount(value)
    if n is None:
        return f"has a {label} of “{str(value)[:40]}”, which is not a number"
    return f"has a negative {label} ({n:,.2f})" if n < 0 else None


# ── Header extraction ────────────────────────────────────────────────────────


# Match "MASTER WAY BILL NUMBER: 106-31244382" or similar variants
MASTER_WAYBILL_RE = re.compile(
    r"(?:MASTER\s*WAY[\s]*BILL[\s]*(?:NO|NUMBER)?[\s:.\-]*)?(106-\d{6,})",
    re.IGNORECASE,
)
VAT_NO_RE = re.compile(r"VAT[\s.]*NO[\s.]*[/]?[\s\"]*N[\"]?\s*NO[\s.:\s]*([\w\d]+)", re.IGNORECASE)


def _find_master_waybill(ws) -> str:
    """Look across the top rows for the master waybill number."""
    for row in range(1, 10):
        for col in range(1, 20):
            v = ws.cell(row=row, column=col).value
            if not isinstance(v, str):
                continue
            m = MASTER_WAYBILL_RE.search(v)
            if m:
                return m.group(1)
    return ""


def _find_cargo_reporter(ws) -> str:
    """Find the cargo reporter (usually 'TRINIDAD AND TOBAGO POSTAL CORPORATION')."""
    for row in range(1, 10):
        for col in range(1, 20):
            v = ws.cell(row=row, column=col).value
            if not isinstance(v, str):
                continue
            if "CARGO REPORTER" in v.upper():
                # Pull whatever follows the colon
                if ":" in v:
                    return v.split(":", 1)[1].strip()
                return v.strip()
    return "TTPOST"


def _find_vat_no(ws) -> str:
    """Find the broker's VAT / 'N' number."""
    for row in range(1, 10):
        for col in range(1, 20):
            v = ws.cell(row=row, column=col).value
            if not isinstance(v, str):
                continue
            m = VAT_NO_RE.search(v)
            if m:
                return m.group(1).strip()
    return ""


# ── Data row extraction ──────────────────────────────────────────────────────


# Headers we look for in the column-header row, to confirm we found the right row
EXPECTED_HEADERS = ("LINE NO", "HAWB", "SHIPPER", "IMPORTER", "DESCRIPTION")


def _find_header_row(ws) -> int:
    """Find the row index containing the column headers."""
    for row in range(1, min(ws.max_row + 1, 30)):
        # Concatenate all cell values in this row
        row_text = " | ".join(
            _to_str(ws.cell(row=row, column=col).value).upper()
            for col in range(1, 17)
        )
        # Need at least 3 of the expected headers
        matches = sum(1 for h in EXPECTED_HEADERS if h in row_text)
        if matches >= 3:
            return row
    return 9  # default to row 9 (TTPOST default)


MAX_ROWS = 10_000
_TOTAL_ROW = re.compile(
    r"(?:grand\s+|sub[\s-]?)?totals?(?:\W+(?:cost|value|amount|cif|freight|weight|packages|pkgs|usd?|ttd?)|\W)*", re.IGNORECASE)
_LABELS = dict(zip("BCDEFGHJK", ("waybill", "shipper", "importer", "description", "packages", "weight", "THN", "cost", "freight")))


def _uncached_formulas(file_bytes: bytes, title: str, ws, start_row: int) -> Dict[int, str]:
    """{row: label} for formulas saved without a result, which otherwise read as blank cells."""
    wb = load_workbook(io.BytesIO(file_bytes), read_only=True)
    try:
        return {
            cell.row: _LABELS[cell.column_letter]
            for cells in wb[title].iter_rows(min_row=start_row, min_col=2, max_col=11) for cell in cells
            if cell.data_type == "f" and cell.column_letter in _LABELS and ws.cell(cell.row, cell.column).value is None}
    finally:
        wb.close()


def _read_data_rows(ws, start_row: int, formulas: Dict[int, str],
                    warnings: List[str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Every row to the end of the sheet, as (lines, rejected). Blank rows between
    entries don't end the data. A row that holds something but isn't a usable
    entry is rejected with the reason, never dropped or imported with a guess.
    """
    lines: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    for row in range(start_row, ws.max_row + 1):
        # Column A is a printed line number and I, L onwards are the template's
        # own rate and tax formulas; those alone don't make an entry.
        cell = {c: ws[f"{c}{row}"] for c in _LABELS}
        text = {c: _to_str(v.value) for c, v in cell.items()}
        if row not in formulas and not any(t and cell[c].value != 0 for c, t in text.items()):
            continue
        described, costed, named = text["E"], text["J"], text["B"] or text["C"] or text["D"]

        reason = None
        if any(_TOTAL_ROW.fullmatch(t) for t in (_to_str(ws[f"A{row}"].value), text["B"], text["C"], text["D"], described)):
            reason = "looks like a totals row"
        elif row in formulas:
            reason = (f"has a {formulas[row]} formula with no saved result. Open the file in Excel, save it "
                      "and upload it again")
        elif error := next((c for c, v in cell.items() if v.data_type == "e"), None):
            reason = f"has an Excel error ({text[error]}) as its {_LABELS[error]}"
        elif problem := _money_problem(cell["J"].value, "cost") or _money_problem(cell["K"].value, "freight"):
            reason = problem
        elif not described and (not costed or cell["J"].value == 0):
            reason = "has no description and no cost"
        elif not named and not (described and costed):
            reason = "has no waybill, shipper or importer, and no " + ("cost" if described else "description")
        if reason:
            rejected.append({"row": row, "reason": reason, "text": " / ".join(filter(None, text.values()))[:80]})
            continue
        if not costed:
            warnings.append(f"Row {row}: no cost is given, so no duty or tax is worked out until you enter one.")
        lines.append({
            "hawb": text["B"],
            "shipper": text["C"],
            "importer": text["D"],
            "description": described,
            "packages": int(_count(cell["F"], "packages", row, 1, warnings)),
            "weight_kg": _count(cell["G"], "weight", row, 0, warnings),
            "thn": text["H"].replace(".", ""),
            "cost_usd": parse_amount(cell["J"].value) or 0.0,
            "freight_usd": parse_amount(cell["K"].value) or 0.0,
            "source_row": row,
        })
    return lines, rejected


# ── Public API ───────────────────────────────────────────────────────────────


@decoding()
def parse_ttpost_template(file_bytes: bytes) -> Dict[str, Any]:
    """
    Parse a TTPOST express-consignment Excel template into a structured dict.

    Returns:
        {
            "manifest_no": "106-31244382",
            "cargo_reporter": "TRINIDAD AND TOBAGO POSTAL CORPORATION",
            "vat_no": "V117369",
            "lines": [
                {"hawb": "...", "shipper": "...", "importer": "...",
                 "description": "...", "packages": 1, "weight_kg": 1.0,
                 "thn": "" (or pre-filled), "cost_usd": 21.0,
                 "freight_usd": 0.0, "source_row": 10},
                ...
            ],
            "rejected": [{"row": 14, "reason": "...", "text": "..."}],  # rows that hold data but no entry
            "warnings": ["..."]  # parsing issues that didn't block import
        }

    Raises:
        ValueError: if the file is unreadable or has no recognizable structure.
    """
    try:
        wb = load_workbook(io.BytesIO(file_bytes), data_only=True)
    except Exception as e:
        raise ValueError(f"Could not open Excel file: {e}")

    if not wb.sheetnames:
        raise ValueError("Excel file has no sheets")

    ws = wb.active

    warnings: List[str] = []

    manifest_no = _find_master_waybill(ws)
    if not manifest_no:
        warnings.append(
            "Could not find master waybill number in header (looked for pattern '106-XXXXXX'). "
            "You'll need to set it manually."
        )

    cargo_reporter = _find_cargo_reporter(ws)
    vat_no = _find_vat_no(ws)

    header_row = _find_header_row(ws)
    data_start = header_row + 1

    if ws.max_row > data_start + MAX_ROWS:
        raise ValueError(f"The sheet runs to row {ws.max_row:,}. A manifest can have at most {MAX_ROWS:,} rows. "
                         "Delete the rows below the last entry and upload it again.")
    formulas = _uncached_formulas(file_bytes, ws.title, ws, data_start)
    lines, rejected = _read_data_rows(ws, data_start, formulas, warnings)
    if not lines and not rejected:
        raise ValueError(
            f"No data rows found starting at row {data_start}. "
            f"Make sure the file is a TTPOST express-consignment worksheet."
        )

    return {
        "manifest_no": manifest_no,
        "cargo_reporter": cargo_reporter,
        "vat_no": vat_no,
        "header_row": header_row,
        "data_start_row": data_start,
        "lines": lines,
        "rejected": rejected,
        "warnings": warnings,
    }


def summarize_parsed(parsed: Dict[str, Any]) -> Dict[str, Any]:
    """Compact summary for logging / UI feedback."""
    return {
        "manifest_no": parsed["manifest_no"],
        "lines": len(parsed["lines"]),
        "warnings": parsed["warnings"],
    }
