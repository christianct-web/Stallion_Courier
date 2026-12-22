from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Table, TableStyle

from ..broker_profile import get_broker_profile
from .doc_branding import draw_stallion_wordmark
from .extraction_service import parse_amount
from .worksheet_service import calculate_from_dict

GENERATED_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "generated"
GENERATED_DIR.mkdir(parents=True, exist_ok=True)

# ── Design constants ──────────────────────────────────────────────────────────
GREEN_DARK  = colors.HexColor("#1A5C3A")
GREEN_MID   = colors.HexColor("#2E7D52")
GREEN_LIGHT = colors.HexColor("#EBF5EE")
INK         = colors.HexColor("#111827")
INK_MID     = colors.HexColor("#374151")
INK_LIGHT   = colors.HexColor("#6B7280")
BORDER      = colors.HexColor("#D1D5DB")
PAGE_BG     = colors.HexColor("#F9FAFB")
WHITE       = colors.white


def _fmt(v: float, prefix: str = "TT$") -> str:
    return f"{prefix} {v:,.2f}"


_USUAL_USER_FEE = 40.0
_CENTS = 0.02  # three taxes rounded one by one can be this far from a rounded total
_TAXES = (("duty", "Import Duty"), ("surcharge", "Import Surcharge"), ("vat", "Value Added Tax (VAT)"))
_WORKSHEET_NUMBERS = (
    "invoice_value_foreign", "inland_foreign", "uplift_pct", "fob_foreign", "exchange_rate", "freight_foreign",
    "insurance_foreign", "other_charges_foreign", "other_foreign", "deduction_foreign", "cif_local", "duty_rate_pct",
    "surcharge_rate_pct", "vat_rate_pct", "duty", "surcharge", "vat", "customs_user_fee", "extra_fees_local",
    "ces_fee_1", "ces_fees", "ces_fee_2", "total_assessed")


def usable_amount(v: Any, what: str) -> Optional[float]:
    """A number of zero or more, None when nothing was given. Anything else raises ValueError."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    n = parse_amount(v)
    if n is None or n < 0:
        raise ValueError(f"The {what} is “{str(v)[:40]}”, which is not an amount that can be billed. Correct it first.")
    return n


def invoice_breakdown(declaration: Dict[str, Any], brokerage_fee: float = 0.0) -> Dict[str, Any]:
    """Every figure a brokerage invoice prints. The on-screen preview and the PDF both use this.

    An amount is either saved on the declaration, and billed as saved, or named
    in ``issues``. With issues, the invoice is only issued once a person has
    acknowledged ``check``, which covers this declaration and all its figures.
    A saved amount that isn't a usable number raises ValueError.
    """
    ws = declaration.get("worksheet") or {}
    ws = {k: usable_amount(ws.get(k), f"saved {k.replace('_', ' ')}") for k in _WORKSHEET_NUMBERS}
    item_values = [usable_amount(item.get("itemValue"), f"value of item {i}")
                   for i, item in enumerate(declaration.get("items") or [], start=1)]
    issues: List[str] = []

    currency = (declaration.get("header") or {}).get("currency")
    if not currency:
        currency = "USD"
        issues.append("No currency is saved. USD is printed.")
    if not ws["exchange_rate"]:
        ws["exchange_rate"] = 6.77
        issues.append("No exchange rate is saved. 6.77 was used.")
    rate = ws["exchange_rate"]
    calc = calculate_from_dict(ws)

    # ── CIF ──
    goods = ws["fob_foreign"] or ws["invoice_value_foreign"]
    if goods is None:
        goods = 0.0
        issues.append("No goods value is saved.")
    valuation = [("Invoice Value (FOB)", goods), *(row for row in (
        ("Inland charges and uplift", calc["fob_f"] - goods), ("Freight", calc["freight_f"]),
        ("Insurance", calc["insurance_f"]), ("Other charges", calc["other_f"]), ("Deductions", -calc["deduct_f"]),
    ) if round(row[1], 2))]
    worked_out, cif = calc["cif_l"], ws["cif_local"]
    if cif is None:
        cif = worked_out
        issues.append(f"No CIF value is saved. {_fmt(cif)} was worked out from the goods value, charges and exchange rate shown.")
    elif abs(cif - worked_out) > _CENTS:
        issues.append(f"The saved CIF value is {_fmt(cif)}, but the goods value, charges and exchange rate shown "
                      f"work out to {_fmt(worked_out)}. The saved value is billed.")
    if abs(cif - worked_out) <= _CENTS:
        valuation.append((f"CIF Value ({currency} × {rate:.5f})", calc["cif_f"]))

    # ── charges ──
    total, user_fee, extra = ws["total_assessed"], ws["customs_user_fee"], ws["extra_fees_local"]
    missing = ", ".join(label for key, label in _TAXES if ws[key] is None)
    charges = [(label, calc[key]) for key, label in _TAXES if total is None or ws[key] is not None]
    charges = [c for c in [*charges, ("Container Examination Fees", calc["ces1"] + calc["ces2"])] if c[1]]

    # The user fee is saved under either name. Under both, equal amounts can be
    # one fee or two; the saved total says which.
    fees = [("Customs User Fee", v) for v in (user_fee, extra) if v is not None][:1]
    readings = [fees]
    if user_fee is not None and extra is not None:
        two = [("Port / Other Fees", extra), *fees]
        readings = [fees, two] if user_fee == extra else [two]

    def added(rows: List[tuple]) -> float:
        return round(sum(amount for _, amount in rows), 2)

    if total is None:
        if not fees:
            fees = [("Customs User Fee", _USUAL_USER_FEE)]
            issues.append(f"No customs user fee is saved. The usual {_fmt(_USUAL_USER_FEE)} was used.")
        else:
            fees = readings[0]
        charges += fees
        total = added(charges)
        issues.append("No assessed total is saved. The amounts shown were added up.")
        if missing:
            issues.append(f"No amount is saved for {missing}. It was worked out from the worksheet's rates on a CIF of {_fmt(worked_out)}.")
        if user_fee and extra:
            issues.append(f"A customs user fee of {_fmt(user_fee)} and other fees of {_fmt(extra)} are both saved, and no "
                          f"assessed total says whether both apply. {'One is' if user_fee == extra else 'Both are'} billed.")
    else:
        total = round(total, 2)
        charges += next((r for r in readings if abs(added(charges + r) - total) <= _CENTS), readings[0])
        parts = added(charges)
        gap = round(total - parts, 2)
        if abs(gap) > _CENTS:
            charges.append(("Assessed amount not broken down", gap))
            issues.append(f"The saved total is {_fmt(total)}, but the saved duty, taxes and fees come to {_fmt(parts)}: "
                          f"a difference of {_fmt(gap)}. The saved total is billed.")
        elif gap:
            charges.append(("Rounding", gap))
        if missing:
            issues.append(f"No amount is saved for {missing}, so none is shown.")
        if not fees:
            issues.append("No customs user fee is saved, so none is shown.")

    out = {
        "currency": currency, "exchange_rate": rate,
        "valuation": [{"label": label, "amount": round(amount, 2)} for label, amount in valuation],
        "cif_ttd": round(cif, 2),
        "charges": [{"label": label, "amount": round(amount, 2)} for label, amount in charges],
        "total": total, "brokerage_fee": brokerage_fee, "amount_due": round(total + brokerage_fee, 2), "issues": issues,
    }
    covers = json.dumps([declaration.get("id"), item_values, out], sort_keys=True)
    return {**out, "check": hashlib.sha256(covers.encode()).hexdigest()[:16]}


def generate_brokerage_invoice(
    declaration: Dict[str, Any],
    client: Dict[str, Any],
    brokerage_fee_ttd: float = 0.0,
    invoice_number: str = "",
    notes: str = "",
) -> tuple[str, str]:
    """
    Generate a brokerage invoice PDF for a cleared declaration.
    Returns (doc_id, file_path_str).
    """
    doc_id = f"brokerage-inv-{uuid.uuid4().hex[:10]}"
    out_path = GENERATED_DIR / f"{doc_id}.pdf"

    header    = declaration.get("header", {})
    worksheet = declaration.get("worksheet", {})
    items     = declaration.get("items", [])
    decl_ref  = declaration.get("reference_number") or header.get("declarationRef", "—")

    # ── Financial figures ─────────────────────────────────────────────────────
    b = invoice_breakdown(declaration, brokerage_fee_ttd)
    currency        = b["currency"]

    def _fmt_foreign(v: float) -> str:
        return f"{currency} {v:,.2f}"

    # ── Date / reference ──────────────────────────────────────────────────────
    now_str   = datetime.now().strftime("%d %B %Y")
    inv_no    = invoice_number or f"FFF-{datetime.now().strftime('%Y%m')}-{doc_id[-6:].upper()}"
    receipt_no = declaration.get("receipt_number", "")

    # ── Canvas setup ──────────────────────────────────────────────────────────
    w_pt, h_pt = A4
    c = canvas.Canvas(str(out_path), pagesize=A4)

    def line(x1, y1, x2, y2, color=BORDER, width=0.5):
        c.setStrokeColor(color)
        c.setLineWidth(width)
        c.line(x1, y1, x2, y2)

    def text(x, y, s, font="Helvetica", size=9, color=INK, align="left"):
        c.setFont(font, size)
        c.setFillColor(color)
        if align == "right":
            c.drawRightString(x, y, str(s))
        elif align == "center":
            c.drawCentredString(x, y, str(s))
        else:
            c.drawString(x, y, str(s))

    L, R = 40, w_pt - 40  # left / right margin x positions
    y = h_pt - 40

    # ── GREEN HEADER BAND ─────────────────────────────────────────────────────
    c.setFillColor(GREEN_DARK)
    c.rect(0, h_pt - 90, w_pt, 90, fill=1, stroke=0)

    used_wordmark = draw_stallion_wordmark(c, L, h_pt - 53, height=34)
    if used_wordmark:
        text(L + 104, h_pt - 40, "Brokerage Invoice", "Helvetica", 11, colors.HexColor("#9DC8AC"))
    else:
        text(L, h_pt - 32, "STALLION", "Helvetica-Bold", 22, WHITE)
        text(L, h_pt - 50, "Brokerage Invoice", "Helvetica", 11, colors.HexColor("#9DC8AC"))
    text(R, h_pt - 32, inv_no, "Helvetica-Bold", 11, WHITE, align="right")
    text(R, h_pt - 50, now_str, "Helvetica", 9, colors.HexColor("#9DC8AC"), align="right")

    # ── GREEN ACCENT LINE ─────────────────────────────────────────────────────
    c.setFillColor(GREEN_MID)
    c.rect(0, h_pt - 94, w_pt, 4, fill=1, stroke=0)

    y = h_pt - 115

    # ── ADDRESS BLOCK ─────────────────────────────────────────────────────────
    # Bill To (left)
    text(L, y, "BILL TO", "Helvetica-Bold", 7, INK_LIGHT)
    y -= 14
    client_name = client.get("name", header.get("consigneeName", "—"))
    text(L, y, client_name, "Helvetica-Bold", 10, INK)
    y -= 13
    if client.get("tin"):
        text(L, y, f"TIN: {client['tin']}", "Helvetica", 9, INK_MID)
        y -= 12
    if client.get("address"):
        for addr_line in client["address"].split("\n")[:3]:
            text(L, y, addr_line.strip(), "Helvetica", 9, INK_MID)
            y -= 12
    if client.get("contact_name"):
        text(L, y, f"Attn: {client['contact_name']}", "Helvetica", 9, INK_LIGHT)
        y -= 12

    # Prepared by (right col)
    bp = get_broker_profile()
    rx = w_pt / 2 + 10
    ry = h_pt - 115
    text(rx, ry, "PREPARED BY", "Helvetica-Bold", 7, INK_LIGHT)
    ry -= 14
    text(rx, ry, bp["firm"], "Helvetica-Bold", 10, INK)
    ry -= 13
    text(rx, ry, bp["address"], "Helvetica", 9, INK_MID)
    ry -= 12
    text(rx, ry, f"Tel: {bp['phone']}", "Helvetica", 9, INK_MID)

    y = min(y, ry) - 18
    line(L, y, R, y)
    y -= 16

    # ── DECLARATION SUMMARY BOX ───────────────────────────────────────────────
    c.setFillColor(GREEN_LIGHT)
    c.setStrokeColor(BORDER)
    c.setLineWidth(0.5)
    c.rect(L, y - 58, R - L, 64, fill=1, stroke=1)

    text(L + 10, y - 8,  "Declaration Reference",  "Helvetica-Bold", 8, INK_LIGHT)
    text(L + 10, y - 20, decl_ref,                 "Helvetica-Bold", 10, GREEN_DARK)

    col2 = L + (R - L) / 4
    text(col2, y - 8,  "Consignee Code",            "Helvetica-Bold", 8, INK_LIGHT)
    text(col2, y - 20, header.get("consigneeCode", "—"), "Helvetica", 10, INK)

    col3 = L + (R - L) / 2
    text(col3, y - 8,  "Port of Entry",             "Helvetica-Bold", 8, INK_LIGHT)
    text(col3, y - 20, header.get("port", "—"),     "Helvetica", 10, INK)

    col4 = L + (R - L) * 3 / 4
    text(col4, y - 8,  "ASYCUDA Receipt No.",       "Helvetica-Bold", 8, INK_LIGHT)
    text(col4, y - 20, receipt_no or "Pending",      "Helvetica", 10, INK)

    # Row 2
    text(L + 10, y - 36, "Invoice No.",              "Helvetica-Bold", 8, INK_LIGHT)
    text(L + 10, y - 48, header.get("invoiceNumber","—"), "Helvetica", 9, INK_MID)
    text(col2,   y - 36, "Vessel / Flight",          "Helvetica-Bold", 8, INK_LIGHT)
    text(col2,   y - 48, header.get("vesselName","—"), "Helvetica", 9, INK_MID)
    text(col3,   y - 36, "AWB / B/L",                "Helvetica-Bold", 8, INK_LIGHT)
    text(col3,   y - 48, header.get("blAwbNumber","—"), "Helvetica", 9, INK_MID)
    text(col4,   y - 36, "Rotation No.",             "Helvetica-Bold", 8, INK_LIGHT)
    text(col4,   y - 48, header.get("rotationNumber","—"), "Helvetica", 9, INK_MID)

    y -= 74
    line(L, y, R, y)
    y -= 16

    # ── GOODS TABLE ───────────────────────────────────────────────────────────
    text(L, y, "GOODS / LINE ITEMS", "Helvetica-Bold", 8, INK_LIGHT)
    y -= 12

    # Header row
    c.setFillColor(GREEN_DARK)
    c.rect(L, y - 14, R - L, 18, fill=1, stroke=0)
    cols_x = [L + 4, L + 200, L + 290, L + 360, L + 440]
    col_hdrs = ["Description", "HS Code", "Qty", "Gross KG", f"Item Value ({currency})"]
    for cx, ch in zip(cols_x, col_hdrs):
        text(cx, y - 10, ch, "Helvetica-Bold", 7, WHITE)
    y -= 18

    for i, item in enumerate(items[:20]):  # cap at 20 line items
        row_bg = GREEN_LIGHT if i % 2 == 0 else WHITE
        c.setFillColor(colors.HexColor("#EBF5EE") if i % 2 == 0 else colors.white)
        c.rect(L, y - 13, R - L, 16, fill=1, stroke=0)
        c.setStrokeColor(BORDER)
        c.setLineWidth(0.3)
        c.rect(L, y - 13, R - L, 16, fill=0, stroke=1)

        desc = str(item.get("description", "—"))[:55]
        hs   = str(item.get("hsCode") or item.get("tarification_hscode_commodity_code", "—"))
        qty  = str(item.get("qty", "—"))
        gkg  = f"{float(item.get('grossKg', 0) or 0):,.1f}"
        val  = usable_amount(item.get("itemValue"), "item value")
        val  = "—" if val is None else f"{val:,.2f}"  # a missing value is not 0.00

        text(cols_x[0], y - 9, desc, "Helvetica", 7.5, INK)
        text(cols_x[1], y - 9, hs,   "Helvetica", 7.5, INK_MID)
        text(cols_x[2], y - 9, qty,  "Helvetica", 7.5, INK_MID)
        text(cols_x[3], y - 9, gkg,  "Helvetica", 7.5, INK_MID)
        text(R - 4,     y - 9, val,  "Helvetica", 7.5, INK_MID, align="right")
        y -= 16

    if len(items) > 20:
        text(L + 4, y - 7, f"and {len(items) - 20} more items; the totals below cover all of them", "Helvetica-Oblique", 7.5, INK_LIGHT)
        y -= 10

    y -= 10
    line(L, y, R, y)
    y -= 18

    def footer():
        line(L, 52, R, 52, BORDER, 0.5)
        text(L,  40, f"{bp['firm']}  |  Registered Customs Broker  |  T&T", "Helvetica", 7.5, INK_LIGHT)
        text(R,  40, f"Generated by Stallion  ·  {now_str}", "Helvetica", 7.5, INK_LIGHT, align="right")
        text(w_pt / 2, 28, "This document is a brokerage invoice only. ASYCUDA SAD C82 is the official customs declaration.", "Helvetica-Oblique", 7, INK_LIGHT, align="center")

    # The figures stay together: if everything from here to the amount due
    # doesn't fit above the footer, all of it goes on the next page.
    note_lines = notes.split("\n")[:3] if notes else []
    height = 152 + 15 * (len(b["valuation"]) + 1 + len(b["charges"])) + 12 * len(note_lines)
    if y - height < 60:
        footer()
        c.showPage()
        y = h_pt - 50
        text(L, y, f"{inv_no}  ·  {decl_ref}", "Helvetica", 9, INK_MID)
        y -= 24

    # ── DUTY / TAX BREAKDOWN ──────────────────────────────────────────────────
    text(L, y, "DUTY & TAX ASSESSMENT", "Helvetica-Bold", 8, INK_LIGHT)
    y -= 14

    col_l = L + 10
    col_r = R - 10
    row_h = 15

    def fin_row(label, amount_str, bold=False, green=False):
        nonlocal y
        font = "Helvetica-Bold" if bold else "Helvetica"
        col = GREEN_DARK if green else (INK if bold else INK_MID)
        text(col_l, y, label, font, 9, col)
        text(col_r, y, amount_str, font, 9, col, align="right")
        y -= row_h

    for row in b["valuation"]:
        fin_row(row["label"],         _fmt_foreign(row["amount"]))
    fin_row("CIF Value (TTD)",        _fmt(b["cif_ttd"]))
    y -= 4
    line(col_l, y, col_r, y, BORDER, 0.3)
    y -= 10
    for charge in b["charges"]:
        fin_row(charge["label"], _fmt(charge["amount"]))

    y -= 4
    line(col_l, y, col_r, y, GREEN_DARK, 0.8)
    y -= 12
    fin_row("Total Government Charges", _fmt(b["total"]), bold=True)

    y -= 8
    line(L, y, R, y, BORDER, 0.5)
    y -= 16

    # ── BROKERAGE FEE SECTION ─────────────────────────────────────────────────
    text(L, y, "BROKERAGE SERVICES", "Helvetica-Bold", 8, INK_LIGHT)
    y -= 14

    fin_row("Customs Clearance & Documentation Services", _fmt(brokerage_fee_ttd))

    for note_line in note_lines:
        text(col_l, y, note_line.strip(), "Helvetica-Oblique", 8, INK_LIGHT)
        y -= 12

    y -= 6
    line(col_l, y, col_r, y, BORDER, 0.3)
    y -= 12

    # ── GRAND TOTAL BOX ───────────────────────────────────────────────────────
    c.setFillColor(GREEN_DARK)
    c.rect(L, y - 22, R - L, 28, fill=1, stroke=0)
    text(L + 14, y - 10, "TOTAL AMOUNT DUE", "Helvetica-Bold", 10, WHITE)
    text(R - 14, y - 10, _fmt(b["amount_due"]), "Helvetica-Bold", 13, WHITE, align="right")
    text(L + 14, y - 20, "Government charges + brokerage fee", "Helvetica", 7.5, colors.HexColor("#9DC8AC"))
    y -= 36

    footer()
    c.save()
    return doc_id, str(out_path)
