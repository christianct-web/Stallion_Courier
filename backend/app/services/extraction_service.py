"""Turn whatever a document reader returned into values Stallion can store.

The model's output is untrusted: it can be malformed, incomplete, or steered by
text printed inside the document. Only the fields listed here survive, each
checked for type and shape. Regulatory choices (CPC, duty and VAT rates, status)
are not on the list, so no document can set them.
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional

MAX_LINES = 500
MAX_TEXT = 500
MAX_AMOUNT = 1e12

_TEXT_FIELDS = (
    "consigneeName", "consigneeAddress", "consignorName", "consignorAddress",
    "invoiceNumber", "invoiceDate", "deliveryTerms", "blAwbNumber", "blAwbDate",
    "shippedOnBoardDate", "shippedOnBoardLabel", "vesselOrFlight", "rotationNumber",
    "portOfLoading", "portOfDischarge", "packageType", "containerNumber", "sealNumber",
    "description",
)
_COUNTRY_FIELDS = ("countryOfOrigin", "exportCountryCode", "countryOfExport")
_NUMBER_FIELDS = ("freightCharges", "packageCount", "grossWeightKg", "netWeightKg")
_CERTIFICATE_FIELDS = ("type", "number", "issueDate", "issuer", "country")
# The reader is told to use `unreadable`, but may say it in a note instead.
_UNREADABLE = re.compile(
    r"unread|illegib|not (?:legible|readable)|blurr|cut off|truncat|missing pages?|pages? (?:\w+ ){0,3}missing"
    r"|can ?not (?:be )?read|could not (?:be )?read|(?:can|could)n['’]t (?:be )?read|too (?:faint|dark)", re.I)
_AMOUNT = re.compile(r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")


class ExtractionFailed(Exception):
    """The AI reader produced nothing usable. The message is shown to the user."""


def parse_amount(v: Any) -> Optional[float]:
    """A finite number, or None. Accepts "US$ 1,234.50"; refuses ambiguous text
    such as "1.234,50" rather than guessing."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, str):
        s = re.sub(r"^(-?)\s*(?:[A-Za-z]{2,3}\s*)?[$€£]?\s*", r"\1", v.strip())
        if not _AMOUNT.fullmatch(s):
            return None
        v = s.replace(",", "")
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) and abs(n) < MAX_AMOUNT else None


def _text(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return None
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(v)).strip()[:MAX_TEXT]
    return s or None


def clean_extraction(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Whitelist and type-check a reader's output.

    ``problems`` in the result lists what a person must look at: values that
    were present but unusable, and lines that don't add up.
    """
    out: Dict[str, Any] = {}
    problems: List[Dict[str, str]] = []

    def problem(field: str, label: str, detail: str, severity: str = "warn") -> None:
        problems.append({"field": field, "label": label, "detail": detail,
                         "status": "review", "severity": severity})

    def number(src: Dict[str, Any], key: str, label: str) -> Optional[float]:
        given = src.get(key)
        if given is None or given == "":
            return None
        n = parse_amount(given)
        if n is None:
            problem(key, f"{label} could not be read as a number", f"The document gave “{_text(given) or '?'}”.")
        return n

    def country(src: Dict[str, Any], key: str) -> Optional[str]:
        c = (_text(src.get(key)) or "").upper()
        return c if re.fullmatch(r"[A-Z]{2}", c) else None

    def hs(src: Dict[str, Any]) -> Optional[str]:
        code = re.sub(r"\s", "", _text(src.get("hsCode")) or "")
        return code if re.fullmatch(r"\d[\d.]{3,14}", code) else None

    for k in _TEXT_FIELDS:
        out[k] = _text(raw.get(k))
    for k in _COUNTRY_FIELDS:
        out[k] = country(raw, k)
    out["hsCode"] = hs(raw)
    out["declarationType"] = "export" if str(raw.get("declarationType")).lower() == "export" else "import"

    currency = (_text(raw.get("currency")) or "").upper()
    out["currency"] = currency if re.fullmatch(r"[A-Z]{3}", currency) else None

    for k in _NUMBER_FIELDS:
        n = number(raw, k, k)
        if n is not None and n < 0:
            problem(k, f"{k} is negative", "Ignored. Enter it by hand if it applies.")
            n = None
        out[k] = n
    invoice_total = out["invoiceValueForeign"] = number(raw, "invoiceValueForeign", "Invoice value")

    given_lines = raw.get("lineItems")
    given_lines = [li for li in given_lines if isinstance(li, dict)] if isinstance(given_lines, list) else []
    if len(given_lines) > MAX_LINES:
        problem("lineItems", f"Only the first {MAX_LINES} lines were taken",
                f"The document has {len(given_lines)}. Add the rest by hand or split the invoice.", "critical")
        given_lines = given_lines[:MAX_LINES]

    lines: List[Dict[str, Any]] = []
    for i, li in enumerate(given_lines, start=1):
        qty = number(li, "quantity", f"Line {i} quantity")
        unit = number(li, "unitPrice", f"Line {i} unit price")
        total = number(li, "lineTotal", f"Line {i} total")
        worked = round(unit * qty, 2) if unit is not None and qty is not None else None
        if total is None:
            total = worked
            if total is None:
                problem("exworks_usd", f"Document line {i} has no value",
                        "No line total was found, so the value was left at 0. Enter it from the invoice.", "critical")
            else:
                problem("exworks_usd", f"Document line {i} has no total",
                        f"{qty:g} × {unit:,.2f} = {total:,.2f} was used. Check it against the invoice.")
        elif worked is not None and abs(worked - total) > max(0.05, abs(total) * 0.01):
            problem("exworks_usd", f"Document line {i} doesn't multiply out",
                    f"{qty:g} × {unit:,.2f} is {worked:,.2f}, but the line total reads {total:,.2f}. "
                    "The line total was used.")
        if total is not None and total < 0:
            problem("exworks_usd", f"Document line {i} is negative",
                    "Check whether it is a discount; it lowers the value of the whole job.", "critical")
        lines.append({
            "description": _text(li.get("description")), "hsCode": hs(li),
            "quantity": qty, "unitPrice": unit, "lineTotal": total,
            "countryOfOrigin": country(li, "countryOfOrigin"),
            "grossKg": number(li, "grossKg", f"Line {i} gross weight"),
            "netKg": number(li, "netKg", f"Line {i} net weight"),
        })
    out["lineItems"] = lines

    if lines and invoice_total and all(li["lineTotal"] is not None for li in lines):
        added = round(sum(li["lineTotal"] for li in lines), 2)
        if abs(added - invoice_total) > 0.01 * (len(lines) + 1):
            problem("lineItems", "Lines don't add up to the invoice total",
                    f"The lines come to {added:,.2f}; the invoice total reads {invoice_total:,.2f}. "
                    "A line may be missing or misread.", "critical")

    certs = raw.get("certificates")
    out["certificates"] = [
        {k: _text(c.get(k)) for k in _CERTIFICATE_FIELDS} for c in certs[:20] if isinstance(c, dict)
    ] if isinstance(certs, list) else []
    notes = raw.get("notes")
    out["notes"] = [t for t in map(_text, notes[:30]) if t] if isinstance(notes, list) else []
    # A page nobody could read may hold lines, so the read is not complete.
    unread = raw.get("unreadable")
    unread = [t for t in map(_text, unread[:30]) if t] if isinstance(unread, list) else []
    for t in [*unread, *(n for n in out["notes"] if _UNREADABLE.search(n))]:
        problem("unreadable", "Part of the document could not be read", t, "critical")
    confidence = parse_amount(raw.get("confidence"))
    out["confidence"] = min(1.0, max(0.0, confidence)) if confidence is not None else None
    out["problems"] = problems
    # Set by the caller when the AI reader failed and a basic text scan stood in.
    out["readFailure"] = _text(raw.get("readFailure"))
    return out


def found_anything(ex: Dict[str, Any]) -> bool:
    """False when a read produced no usable fact at all."""
    facts = [ex.get(k) for k in _TEXT_FIELDS if k != "packageType"]
    return bool(ex.get("lineItems") or ex.get("invoiceValueForeign") or ex.get("hsCode") or any(facts)
                or ex.get("freightCharges") is not None)  # zero freight is a fact
