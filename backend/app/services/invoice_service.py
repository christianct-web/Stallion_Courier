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


def invoice_breakdown(declaration: Dict[str, Any]) -> Dict[str, Any]:
    """The government charges a brokerage invoice bills. The on-screen preview and
    the PDF both use this.

    Saved figures are billed as saved. Where the parts don't support the saved
    total, or a figure had to be worked out, ``issues`` says so and the invoice
    is only issued once a person has acknowledged this exact breakdown (``check``).
    """
    ws = declaration.get("worksheet") or {}
    issues: List[str] = []

    def saved(key: str) -> Optional[float]:
        v = ws.get(key)
        return None if v is None or str(v).strip() == "" else float(v)

    rate = saved("exchange_rate")
    if not rate:
        rate = 6.77
        issues.append("No exchange rate is saved. 6.77 was used.")
    calc = calculate_from_dict({**ws, "exchange_rate": rate})

    # ── CIF ──
    fob, cif_foreign, cif = calc["fob_f"], calc["cif_f"], saved("cif_local")
    bare_fob = saved("fob_foreign") or saved("invoice_value_foreign") or 0.0
    bare_cif = round((cif_foreign - fob + bare_fob) * rate, 2)  # without inland charges and uplift
    if cif is None:
        cif = calc["cif_l"]
        if abs(cif - bare_cif) > _CENTS:
            issues.append(f"No CIF value is saved. With inland charges and uplift it is {_fmt(cif)}, which is shown; "
                          f"without them it is {_fmt(bare_cif)}.")
    elif abs(cif - calc["cif_l"]) > _CENTS:
        if abs(cif - bare_cif) <= _CENTS:
            fob, cif_foreign = bare_fob, round(cif_foreign - fob + bare_fob, 2)
        else:
            issues.append(f"The saved CIF value is {_fmt(cif)}, but the worksheet works out to {_fmt(calc['cif_l'])}. "
                          "The saved value is shown.")

    # ── charges ──
    taxes = [("duty", "Import Duty"), ("surcharge", "Import Surcharge"), ("vat", "Value Added Tax (VAT)")]
    missing = [label for key, label in taxes if saved(key) is None]
    exam = calc["ces1"] + calc["ces2"]
    user_fee, extra = saved("customs_user_fee"), saved("extra_fees_local")
    total = saved("total_assessed")

    # The fee is saved under either name, and older records may hold two fees.
    # The saved total decides which reading is right.
    both = user_fee is not None and extra is not None
    if both:
        one, two = [("Customs User Fee", user_fee)], [("Port / Other Fees", extra), ("Customs User Fee", user_fee)]
        readings = [one, two] if user_fee == extra else [two, one]
    elif user_fee is None and extra is None:
        readings = [[("Customs User Fee", _USUAL_USER_FEE)], []]
    else:
        readings = [[("Customs User Fee", user_fee if extra is None else extra)]]

    def rows(worked_out: bool, fees: List[tuple]) -> List[Dict[str, Any]]:
        out = [(label, calc[key] if worked_out or saved(key) is not None else 0.0) for key, label in taxes]
        out = [r for r in [*out, ("Container Examination Fees", exam)] if r[1]] + fees
        return [{"label": label, "amount": round(amount, 2)} for label, amount in out]

    def added(charges: List[Dict[str, Any]]) -> float:
        return round(sum(c["amount"] for c in charges), 2)

    if total is None:
        charges = rows(True, readings[0])
        total = added(charges)
        if missing:
            issues.append(f"No assessed amount is saved for {', '.join(missing)}. It was worked out from the worksheet's rates.")
        if not both and user_fee is None and extra is None:
            issues.append(f"No customs user fee is saved. The usual {_fmt(_USUAL_USER_FEE)} was used.")
        if both and user_fee and extra:
            issues.append(f"A customs user fee of {_fmt(user_fee)} and other fees of {_fmt(extra)} are both saved, and no "
                          f"assessed total says whether both apply. {'One is' if user_fee == extra else 'Both are'} billed.")
    else:
        total = round(total, 2)
        charges = next((c for fees in readings for c in [rows(True, fees)] if abs(added(c) - total) <= _CENTS), None)
        if charges is None:
            charges = rows(False, readings[-1] if user_fee is None and extra is None else readings[0])
            issues.append(f"The saved total is {_fmt(total)}, but the saved duty, taxes and fees come to {_fmt(added(charges))}: "
                          f"a difference of {_fmt(round(total - added(charges), 2))}. The saved total is billed.")
            charges.append({"label": "Assessed amount not broken down", "amount": round(total - added(charges), 2)})
        else:
            if gap := round(total - added(charges), 2):
                charges.append({"label": "Rounding", "amount": gap})
            if user_fee is None and extra is None and not any(c["label"] == "Customs User Fee" for c in charges):
                issues.append("No customs user fee is saved and the saved total does not include one, so none is billed.")

    out = {
        "currency": (declaration.get("header") or {}).get("currency") or "USD", "exchange_rate": rate,
        "fob_foreign": fob, "freight_foreign": calc["freight_f"], "insurance_foreign": calc["insurance_f"],
        "cif_foreign": cif_foreign, "cif_ttd": round(cif, 2),
        "charges": charges, "total": total, "issues": issues,
    }
    return {**out, "check": hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()[:16]}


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
    b = invoice_breakdown(declaration)
    currency        = b["currency"]
    grand_total_all = b["total"] + brokerage_fee_ttd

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
        val  = f"{float(item.get('itemValue', 0) or 0):,.2f}"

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

    fin_row("Invoice Value (FOB)",    _fmt_foreign(b["fob_foreign"]))
    if b["freight_foreign"]:
        fin_row("Freight",            _fmt_foreign(b["freight_foreign"]))
    if b["insurance_foreign"]:
        fin_row("Insurance",          _fmt_foreign(b["insurance_foreign"]))
    fin_row(f"CIF Value ({currency} × {b['exchange_rate']:.5f})", _fmt_foreign(b["cif_foreign"]))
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

    if notes:
        for note_line in notes.split("\n")[:3]:
            text(col_l, y, note_line.strip(), "Helvetica-Oblique", 8, INK_LIGHT)
            y -= 12

    y -= 6
    line(col_l, y, col_r, y, BORDER, 0.3)
    y -= 12

    # ── GRAND TOTAL BOX ───────────────────────────────────────────────────────
    c.setFillColor(GREEN_DARK)
    c.rect(L, y - 22, R - L, 28, fill=1, stroke=0)
    text(L + 14, y - 10, "TOTAL AMOUNT DUE", "Helvetica-Bold", 10, WHITE)
    text(R - 14, y - 10, _fmt(grand_total_all), "Helvetica-Bold", 13, WHITE, align="right")
    text(L + 14, y - 20, "Government charges + brokerage fee", "Helvetica", 7.5, colors.HexColor("#9DC8AC"))
    y -= 36

    # ── FOOTER ────────────────────────────────────────────────────────────────
    line(L, 52, R, 52, BORDER, 0.5)
    text(L,  40, f"{bp['firm']}  |  Registered Customs Broker  |  T&T", "Helvetica", 7.5, INK_LIGHT)
    text(R,  40, f"Generated by Stallion  ·  {now_str}", "Helvetica", 7.5, INK_LIGHT, align="right")
    text(w_pt / 2, 28, "This document is a brokerage invoice only. ASYCUDA SAD C82 is the official customs declaration.", "Helvetica-Oblique", 7, INK_LIGHT, align="center")

    c.save()
    return doc_id, str(out_path)
